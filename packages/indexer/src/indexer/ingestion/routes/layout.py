"""Layout analysis route (contract 3.6 `layout_analysis`): the registered document parser through the model
gateway (`TaskType.layout_analysis`, decision rules and data policy of 1.10/1.7): the pages of a page document in
ranges, and each image a page draws alone for OCR.

Plan (`plan_units`, from the pre-inspection units and the local reading of `routes.pdf_pages`)
- Every page is read by the parser as before (headings, tables, positions), in ranges of at most `range_pages`
  consecutive pages sent as one PDF of those pages. A range that keeps failing is split into single pages (`split`).
- A range holds pages that are all scanned or all not (`scanned_pages`): scanned ones are read with forced OCR (a
  PDF parser reads the text layer otherwise, and a scan has none worth reading).
- Each image a page draws is also sent alone for OCR, one unit per distinct image (`pdf_pages.image_identity`: an
  image drawn on many pages is read once), as images of Office documents are. Not for scans (the page read is the
  image read), rotated pages (the image box is not known), or images under the size limit.
- PNG/JPEG documents are one unit: the file itself.
Each unit is one gateway call (`read_unit`) whose result is normalized to source pages (`unit_result`): the page
numbers of a range are mapped back to the source, an image's elements keep boxes relative to the image.

Results are kept per page, not per request (`unit_result`): a page an answer confirms keeps its elements; a page it
leaves unconfirmed is read again on its own.

Assembly (`assemble`): per confirmed page, every element the parser returned, with each drawn image and its own OCR
(`parsing.visual`) added next to the element it lies in; the OCR adds to the parser's reading and never replaces
it. A page no answer confirmed keeps the local reading instead: the text layer and each drawn image with its OCR.
What could not be read stays visible: a page or image left for a parser that cannot be used is `_deferred`, an image
whose OCR failed is `_failed`, a page asked for and not delivered is a failed page region (or a failed page when it
has no text).

No usable parser (1.10 rule 4): no gateway, or the gateway's decision finds no model that passes rule 2 for the
document (none registered or set as default, disabled or unfit, or an external one under `external_transfer =
denied`) or the model cannot be built from its settings or credential. The units are then left unread
(`PARSER_UNAVAILABLE_WARNING`). A provider that exists but fails or times out is transient, not this case.
"""
import tempfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from indexer.contract.documents import Document, DocumentFormat
from indexer.contract.enums import SourceLayer
from indexer.contract.model_refs import TaskType
from indexer.contract.source_units import SourceUnitKind
from indexer.contracts import IndexerError
from indexer.ingestion.parser_output import UnitSpec, normalized_box
from indexer.ingestion.routes.local import LocalContent
from indexer.ingestion.routes.pdf_pages import PAGE_ERRORS, page_image, pages_pdf
from indexer.ingestion.runtime import ModelInvoker
from indexer.model_gateway import ModelCall
from indexer.parsing.contracts import ParseRequest
from indexer.parsing.native_documents import MAX_IMAGE_BYTES, image_for_analysis
from indexer.parsing.visual import figure_reading

# Stable, machine-readable warning in `DocumentProcessingState.quality_warnings` and `DocumentStatusView.warnings`.
PARSER_UNAVAILABLE_WARNING = "parser_unavailable_text_and_tables_only"
# Gateway error codes of a parser that cannot be used for the document (decision rules 2-4, model construction).
NO_PARSER_CODES = frozenset({"MODEL_UNAVAILABLE", "MODEL_NOT_FOUND", "MODEL_TYPE_MISMATCH",
                             "EXTERNAL_PROCESSING_DISABLED"})
FULL_PAGE_SHARE = 0.6
IMAGE_FORMATS = {DocumentFormat.PNG: "png", DocumentFormat.JPEG: "jpg"}
_WHOLE_PAGE = [{"x": 0.0, "y": 0.0}, {"x": 1.0, "y": 0.0}, {"x": 1.0, "y": 1.0}, {"x": 0.0, "y": 1.0}]


def layout_call(document: Document) -> ModelCall:
    return ModelCall(task_type=TaskType.LAYOUT_ANALYSIS, data_policy=document.data_policy,
                     source_document_ids=(document.document_id,), document_selection=document.model_selection,
                     phase="processing")


def error_code(error: Exception) -> str | None:
    """The contract error code a gateway error carries (`ModelError.error`, 1.8), else None."""
    contract_error = getattr(error, "error", None)
    return getattr(contract_error, "code", None) if contract_error is not None else None


def parser_available(gateway: ModelInvoker | None, document: Document) -> bool:
    """Whether the gateway can decide a parser for the document now, without calling it. A transient
    condition (open circuit breaker) counts as available."""
    if gateway is None:
        return False
    try:
        gateway.decide(layout_call(document))
    except Exception as error:  # gateway errors carry the contract `Error`
        if error_code(error) is None:
            raise
        return error_code(error) not in NO_PARSER_CODES
    return True


# --- plan ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LayoutUnit:
    """One parser call: source pages read whole (`ocr`: `force` for scanned pages, whose text a PDF parser reads only
    by OCR), or one image (by digest) with the page and XObject it is taken from."""
    unit_id: str
    pages: tuple[int, ...]
    image: str | None = None
    source_page: int | None = None
    source_name: str | None = None
    ocr: str = "auto"

    def to_json(self) -> dict[str, Any]:
        return {"unit_id": self.unit_id, "pages": list(self.pages), "image": self.image,
                "source_page": self.source_page, "source_name": self.source_name, "ocr": self.ocr}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "LayoutUnit":
        return cls(data["unit_id"], tuple(data["pages"]), data.get("image"), data.get("source_page"),
                   data.get("source_name"), data.get("ocr", "auto"))


def _pages_unit(pages: Sequence[int], ocr: str) -> LayoutUnit:
    return LayoutUnit(f"pages-{pages[0]}-{pages[-1]}", tuple(pages), ocr=ocr)


def split(unit: LayoutUnit) -> list[LayoutUnit]:
    """A range read page by page (one bad page no longer takes its neighbours with it)."""
    return [_pages_unit([page], unit.ocr) for page in unit.pages]


def _area(element: Mapping[str, Any]) -> float:
    box = normalized_box(element)
    return (box.x1 - box.x0) * (box.y1 - box.y0) if box is not None else 0.0


def _is_image(element: Mapping[str, Any]) -> bool:
    return element.get("category") == "image" and bool(element.get("_pdf_image"))


def scanned_pages(specs: Sequence[UnitSpec], content: LocalContent) -> set[int]:
    """Pages that are pictures of a page: the pre-inspection `image` layer, or an image covering `FULL_PAGE_SHARE`
    of the page (a scan with a text layer). Read with forced OCR; their images are not sent alone."""
    full = {element["page"] for element in content.elements
            if _is_image(element) and not element.get("_image_suppressed") and _area(element) >= FULL_PAGE_SHARE}
    return {spec.ordinal for spec in specs if spec.unit_kind == SourceUnitKind.PAGE
            and (spec.source_layer == SourceLayer.IMAGE or spec.ordinal in full)}


def text_pages(content: LocalContent) -> set[int]:
    """Pages whose text layer holds text: a parser's answer that confirms one of them empty contradicts the file."""
    return {element["page"] for element in content.elements if element.get("category") == "paragraph"}


def plan_units(document_format: DocumentFormat, specs: Sequence[UnitSpec], content: LocalContent,
               range_pages: int) -> list[LayoutUnit]:
    """Ranges of consecutive pages that are all scanned or all not (at most `range_pages`), then one unit per
    distinct image drawn on a page that is neither scanned nor rotated (module doc)."""
    if document_format in IMAGE_FORMATS:
        return [LayoutUnit("file", (1,))]
    scanned = scanned_pages(specs, content)
    units: list[LayoutUnit] = []
    run: list[int] = []
    for page in sorted(spec.ordinal for spec in specs if spec.unit_kind == SourceUnitKind.PAGE):
        if run and (page != run[-1] + 1 or len(run) >= range_pages or (page in scanned) != (run[-1] in scanned)):
            units.append(_pages_unit(run, "force" if run[0] in scanned else "auto"))
            run = []
        run.append(page)
    if run:
        units.append(_pages_unit(run, "force" if run[0] in scanned else "auto"))
    rotated = {item["page"] for item in content.notes.get("pdf_pages", ()) if item["rotated"]}
    images: dict[str, list[Mapping[str, Any]]] = {}
    for element in content.elements:
        if (_is_image(element) and element["page"] not in scanned | rotated
                and not element.get("_image_suppressed")):
            images.setdefault(element["_asset_id"], []).append(element)
    for digest, placements in images.items():
        first = placements[0]
        units.append(LayoutUnit(f"image-{digest[:16]}", tuple(sorted({item["page"] for item in placements})),
                                digest, first["page"], first["_pdf_image"]))
    return units


# --- one unit --------------------------------------------------------------------------------------------------


def unit_input(path: Path, document_format: DocumentFormat, unit: LayoutUnit) -> tuple[bytes, str]:
    """What the unit sends (bytes and format). An image the parsers cannot take is `PARSER_INPUT_UNSUPPORTED`."""
    if document_format in IMAGE_FORMATS:
        return path.read_bytes(), IMAGE_FORMATS[document_format]
    try:
        if unit.image is None:
            return pages_pdf(path, unit.pages), "pdf"
        prepared = image_for_analysis(*page_image(path, unit.source_page, unit.source_name))
    except PAGE_ERRORS as error:
        raise IndexerError("PARSER_INPUT_UNSUPPORTED", "원본에서 이 부분을 꺼내지 못했습니다.", 422) from error
    if prepared is None or len(prepared[0]) > MAX_IMAGE_BYTES:
        raise IndexerError("PARSER_INPUT_UNSUPPORTED", "분석할 수 없는 형식이거나 너무 큰 그림입니다.", 422)
    return prepared


def unit_result(unit: LayoutUnit, parsed: Any, usage: Mapping[str, Any], text: Collection[int] = ()
                ) -> dict[str, Any]:
    """The parser's answer as the outcome of each page it was asked for (the request is not the unit of results):
    - confirmed: the adapter vouches the page was read (`ParseResult.unavailable` does not name it: which pages a
      provider's answer accounts for is the adapter's to say) and, when its text layer holds text (`text`), the
      answer carries text on it. An element is not content: an answer that returns, say, an empty figure for a page
      whose text layer has text has not read that page;
    - failed: the parser reports it failed (`ParseResult.failed`);
    - unconfirmed: anything else; it is read again on its own.
    Only confirmed pages keep their elements, on source page numbers. An image's elements are kept as returned
    (boxes relative to the image). An answer that confirms no page and fails none, or names pages outside the
    request, is `PARSE_RESPONSE_INVALID` (the unit is read again)."""
    count = 1 if unit.image is not None else len(unit.pages)
    elements = []
    for element in parsed.elements:
        page = element.get("page", 1)
        if type(page) is not int or not 1 <= page <= count:
            raise IndexerError("PARSE_RESPONSE_INVALID", "파서 결과의 페이지가 요청한 범위를 벗어났습니다.", 502)
        elements.append(element if unit.image is not None else {**element, "page": unit.pages[page - 1]})
    result = {"unit": unit.to_json(), "provider": parsed.provider, "model": dict(usage)}
    if unit.image is not None:
        if parsed.incomplete or parsed.unavailable or parsed.terminal_unavailable:
            raise IndexerError("PARSE_RESPONSE_INVALID", "파서가 그림의 결과를 모두 돌려주지 않았습니다.", 502)
        return {**result, "elements": elements, "confirmed_pages": [], "unconfirmed_pages": [], "failed_pages": []}
    source = {number: page for number, page in enumerate(unit.pages, 1)}
    failed = {source[page] for page in parsed.failed if page in source}
    unavailable = {source[page] for page in set(parsed.unavailable) | set(parsed.terminal_unavailable)
                   if page in source}
    voiced = {element["page"] for element in elements if (element.get("content") or {}).get("text", "").strip()}
    unconfirmed = (unavailable | (set(text) & set(unit.pages)) - voiced) - failed
    confirmed = set(unit.pages) - unconfirmed - failed
    if not confirmed and not failed:
        raise IndexerError("PARSE_RESPONSE_INVALID", "파서 결과로 확인된 쪽이 없습니다.", 502)
    return {**result, "elements": [element for element in elements if element["page"] in confirmed],
            "confirmed_pages": sorted(confirmed), "unconfirmed_pages": sorted(unconfirmed),
            "failed_pages": sorted(failed)}


def read_unit(gateway: ModelInvoker, document: Document, unit: LayoutUnit, data: bytes, suffix: str, *,
              timeout_seconds: float, call: Any, text: Collection[int] = ()) -> dict[str, Any]:
    """One gateway call for the unit (raises the gateway's or the adapter's error). `call.send()` runs right
    before the request goes out (after the provider's concurrency cap let it through). An image is read within the
    parser's own image timeout when it has one (`image_timeout_seconds`, as for images of Office documents)."""
    with tempfile.TemporaryDirectory(prefix="layout-unit-") as folder:
        path = Path(folder) / f"unit.{suffix}"
        path.write_bytes(data)

        def parse(adapter):
            parser = adapter.parser()
            image_limit = getattr(parser, "image_timeout_seconds", None) if unit.image is not None else None
            request = ParseRequest(path, suffix, ocr=unit.ocr,
                                   page_count=1 if unit.image is not None else len(unit.pages),
                                   timeout_seconds=min(timeout_seconds, image_limit) if image_limit else timeout_seconds)
            call.send()
            return parser.parse(request)
        result = gateway.invoke(layout_call(document), parse)
    return unit_result(unit, result.value, result.usage.to_contract(), text)


# --- assembly --------------------------------------------------------------------------------------------------


def _inside(outer, element: Mapping[str, Any]) -> list[dict[str, float]] | None:
    inner = normalized_box(element)
    if outer is None or inner is None:
        return None
    width, height = outer.x1 - outer.x0, outer.y1 - outer.y0
    x0, x1 = outer.x0 + inner.x0 * width, outer.x0 + inner.x1 * width
    y0, y1 = outer.y0 + inner.y0 * height, outer.y0 + inner.y1 * height
    return [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}]


def _ocr(placement: Mapping[str, Any], result: Mapping[str, Any], visual_id: str) -> list[dict[str, Any]]:
    """What the OCR read in the image, placed in this drawing of it (its box on its page); empty when it read
    nothing."""
    outer = normalized_box(placement)

    def place(item: Mapping[str, Any]) -> dict[str, Any]:
        return {"page": placement["page"], "coordinates": _inside(outer, item) or placement["coordinates"]}
    return figure_reading(result["elements"], visual_id=visual_id, asset_id=placement["_asset_id"], place=place)


def _overlap(first: Mapping[str, Any], second: Mapping[str, Any]) -> float:
    """Shared area over the smaller box (0 when either has no box)."""
    a, b = normalized_box(first), normalized_box(second)
    if a is None or b is None:
        return 0.0
    width, height = min(a.x1, b.x1) - max(a.x0, b.x0), min(a.y1, b.y1) - max(a.y0, b.y0)
    smaller = min((a.x1 - a.x0) * (a.y1 - a.y0), (b.x1 - b.x0) * (b.y1 - b.y0))
    return width * height / smaller if width > 0 and height > 0 and smaller > 0 else 0.0


def _unread(element: Mapping[str, Any], *, failed: bool, scope: str = "image") -> dict[str, Any]:
    """A region left unread: `_failed` when it was read and failed, `_deferred` when no parser could read it."""
    return {**element, ("_failed" if failed else "_deferred"): scope}


_EMPTY = {"text": "", "html": ""}


@dataclass(frozen=True)
class _Drawn:
    """An image a page draws and what its own OCR came to: `read` (`reading`: what it read, possibly nothing),
    `failed`, `deferred` (left for a parser that cannot be used), or None (not sent alone: it goes with its page)."""
    element: Mapping[str, Any]
    visual_id: str
    outcome: str | None
    reading: list[dict[str, Any]]

    def shown(self, figure: Mapping[str, Any]) -> list[dict[str, Any]]:
        """`figure` (the image itself, or the parser's figure in its place) and the OCR, sharing one visual id."""
        return [{**figure, "_visual_id": self.visual_id}, *self.reading]

    def kept(self, *, page_lost: bool) -> list[dict[str, Any]]:
        """The image on a page whose own reading does not report it."""
        if self.outcome == "read":
            return self.shown(self.element)
        failed = self.outcome == "failed" or (self.outcome is None and page_lost)
        return [_unread(self.element, failed=failed)]


def _parsed_page(parsed: Sequence[Mapping[str, Any]], drawn: Sequence[_Drawn]) -> list[dict[str, Any]]:
    """A page the parser read: every element it returned, in its order, and each image the page draws added with
    what its own OCR came to (`_Drawn.kept`), right after the parser element it lies in, or at the end. Where an
    image lies decides only where its OCR goes: an overlap says nothing about two readings being the same content,
    so nothing the parser read is replaced or dropped. An image not sent alone is the page read's to report."""
    after: dict[int | None, list[dict[str, Any]]] = {}
    for image in drawn:
        if image.outcome is None:
            continue
        share, index = max(((_overlap(image.element, element), index) for index, element in enumerate(parsed)),
                           default=(0.0, None))
        after.setdefault(index if share > 0 else None, []).extend(image.kept(page_lost=False))
    elements = []
    for index, element in enumerate(parsed):
        elements += [element, *after.get(index, [])]
    return elements + after.get(None, [])


def _local_page(here: Sequence[Mapping[str, Any]], drawn: Sequence[_Drawn], *, lost: bool) -> list[dict[str, Any]]:
    """A page the parser did not read: its local reading, each drawn image kept with what its own OCR came to."""
    by_element = {id(image.element): image for image in drawn}
    elements = []
    for element in here:
        image = by_element.get(id(element))
        elements += image.kept(page_lost=lost) if image is not None else [element]
    return elements


def assemble(content: LocalContent, units: Sequence[LayoutUnit], page_count: int, done: Mapping[str, Mapping],
             failed: Collection[str]) -> tuple[list[dict[str, Any]], set[int], str | None]:
    """Elements of the document, its failed pages and the parser's provider (None when nothing was read).

    A page is read when some answer confirmed it (`unit_result`), whichever request asked for it: its parser
    elements with the OCR of its images (`_parsed_page`). Otherwise it keeps its local reading (`_local_page`), and
    what happened is told apart: asked for and not delivered (an answer failed or left it, or the unit failed) — with
    text of its own it gets a failed page region (its layout, tables and image text were not read), without any it
    is a failed page; only ever left for a parser that cannot be used — a deferred page region when it has no
    text."""
    images = {unit.image: unit for unit in units if unit.image is not None}
    asked: dict[int, list[str]] = {}
    for unit in units:
        if unit.image is None:
            for page in unit.pages:
                asked.setdefault(page, []).append(unit.unit_id)
    confirmed: dict[int, Mapping] = {}
    for result in done.values():
        for page in result.get("confirmed_pages", ()):
            confirmed[page] = result
    notes = {item["page"]: item for item in content.notes.get("pdf_pages", ())}
    local: dict[int, list[dict[str, Any]]] = {}
    for element in content.elements:
        local.setdefault(element.get("page") or 1, []).append(element)

    def drawn_on(page: int) -> list[_Drawn]:
        found = []
        for element in local.get(page, []):
            if not _is_image(element) or element.get("_image_suppressed"):
                continue
            unit, visual_id = images.get(element["_asset_id"]), f"p{page}-i{len(found) + 1}"
            outcome = (None if unit is None else "read" if unit.unit_id in done else
                       "failed" if unit.unit_id in failed else "deferred")
            reading = _ocr(element, done[unit.unit_id], visual_id) if outcome == "read" else []
            found.append(_Drawn(element, visual_id, outcome, reading))
        return found

    elements: list[dict[str, Any]] = []
    failed_pages: set[int] = set()
    for page in range(1, page_count + 1):
        here, drawn = local.get(page, []), drawn_on(page)
        if (result := confirmed.get(page)) is not None:
            elements += _parsed_page([item for item in result["elements"] if item["page"] == page], drawn)
            continue
        requests = asked.get(page, [])
        lost = any(unit_id in done or unit_id in failed for unit_id in requests)  # asked for, not delivered
        whole = {"page": page, "category": "image", "content": _EMPTY, "coordinates": _WHOLE_PAGE}
        if not any(element.get("category") == "paragraph" for element in here):
            if lost:
                failed_pages.add(page)
            elif requests:
                elements.append(_unread(whole, failed=False, scope="page"))
            continue
        elements += _local_page(here, drawn, lost=lost)
        if lost:
            elements.append(_unread(whole, failed=True, scope="page"))
        elif requests and notes.get(page, {}).get("unplaced"):
            elements.append(_unread({"page": page, "category": "image", "content": _EMPTY}, failed=False))
    providers = [result["provider"] for result in done.values()]
    return elements, failed_pages, providers[0] if providers else None
