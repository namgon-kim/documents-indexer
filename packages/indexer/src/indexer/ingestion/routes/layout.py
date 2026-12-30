"""The reading of a document by registered models (contract 2.4 `PageOcr`, 1.10): the whole-document parser
(`TaskType.layout_analysis`) and the image parser (`TaskType.ocr`), through the model gateway with its decision rules
and data policy (1.7).

Plan (`plan_units`, from the pre-inspection units and the local reading of `routes.pdf_pages`)
- By default the whole-document parser is not called. The text a PDF stores as text is read from the source
  (`routes.pdf_pages`), and the image parser reads each picture a page draws, one unit per distinct picture
  (`pdf_pages.image_identity`: a picture drawn on many pages is read once), the page-sized picture of a scan included.
  A PNG or JPEG file is one unit for the image parser, a TIFF one unit per page (rendered to PNG,
  `parsing.tiff_pages`; a page that cannot be rendered is that unit's failure, not the document's). Not read:
  pictures of rotated pages (their box is not known), pictures under the size limit, and pictures that cannot be taken
  out of the source (`unplaced_pages`), which stay visible as not read.
- With the whole-document parser (`page_ocr.whole_document`, chosen for the document) every page of a PDF is read by
  it, in ranges of at most `range_pages` consecutive pages sent as one PDF. A range holds pages that are all scanned or
  all not (`scanned_pages`); scanned ones, or every page with `ocr = force`, are read with forced OCR. A range that
  keeps failing is split into single pages (`split`). Unless every page is forced, the pictures of pages that are not
  scans are also read by the image parser (a page read does not read the text inside a picture). A PNG or JPEG file is
  one unit for the parser. A TIFF takes no such choice.
Each unit is one gateway call (`read_unit`) to the reader of its kind (`LayoutUnit.reader_kind`), whose result is
normalized to source pages (`unit_result`): the page numbers of a range are mapped back to the source, a picture's
elements keep boxes relative to the picture.

Results are kept per page, not per request (`unit_result`): a page an answer confirms keeps its elements; a page it
leaves unconfirmed is read again on its own. Which pages an answer accounts for is the adapter's to say.

Assembly (`assemble`) tells apart, for each page, whether the whole-document parser processed it, what content that yielded and how
complete it is. A processed page keeps every element the parser returned, the OCR elements of its images as the
elements they are (one the page's reading already holds exactly is not repeated), and the lines of its text layer
the answer does not hold; such lines make the page's evidence incomplete (`ParserOutput.incomplete_pages`), and how
much of the text layer the answer holds is measured (`ParserOutput.source_text_recall`). A page not processed keeps everything obtained for it: its text layer and the
OCR its images have (`parsing.visual`). What could not be read stays visible: a page or image left for a parser that
cannot be used is `_deferred`, an image whose OCR failed is `_failed`, a page asked for and not delivered gets a
failed page region, and is a failed page when nothing at all was obtained for it.

Office and HWP documents (DOCX, PPTX, XLSX, HWP, HWPX) have no pages to read: their structure is the local reading's,
and the only units are their pictures, one per distinct picture (`routes.native_images`, `assemble_native`), read by
the image parser with the same rules (read once, results kept, a picture that fails or is over a limit is a gap).

No usable reader (1.10 rule 4): no gateway, or the gateway's decision finds no model that passes rule 2 for the
document (none registered or set as default, disabled or unfit, or an external one under `external_transfer =
denied`) or the model cannot be built from its settings or credential. The two readers are decided apart and neither
stands in for the other: the units of the one that cannot be used are left unread. A provider that exists but fails or
times out is transient, not this case.
"""
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NamedTuple

from indexer.contract.documents import Document, DocumentFormat
from indexer.contract.enums import SourceLayer
from indexer.contract.model_refs import TaskType
from indexer.contract.source_units import SourceUnitKind
from indexer.contracts import IndexerError
from indexer.element_types.html_content import first_table, grid_cells
from indexer.ingestion.formats import NATIVE_FORMATS
from indexer.ingestion.page_ocr import Applied
from indexer.ingestion.parser_output import UnitSpec, has_content, normalized_box, readable_text
from indexer.ingestion.routes.local import LocalContent
from indexer.ingestion.routes.native_images import (
    NativeImages,
    distinct,
    is_image,
    local_images,
)
from indexer.ingestion.routes.pdf_pages import PAGE_ERRORS, page_image, pages_pdf
from indexer.ingestion.runtime import ModelInvoker
from indexer.model_gateway import ModelCall
from indexer.parsing.contracts import ParseRequest
from indexer.parsing.native_documents import MAX_IMAGE_BYTES, prepare_for_analysis, unconverted
from indexer.parsing.tiff_pages import TiffError, page_png
from indexer.parsing.visual import figure_reading

# Stable, machine-readable warning in `DocumentProcessingState.quality_warnings` and `DocumentStatusView.warnings`.
LAYOUT_UNAVAILABLE_WARNING = "layout_analysis_unavailable"  # no usable whole-document analysis model
OCR_UNAVAILABLE_WARNING = "ocr_unavailable"  # no usable image analysis (OCR) model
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


def parser_available(gateway: ModelInvoker | None, document: Document, *, ocr: bool = False) -> bool:
    """Whether the gateway can decide the reader for the document now, without calling it: the document parser, or
    with `ocr` the OCR model that reads images (the two are decided apart). A transient condition (open circuit
    breaker) counts as available."""
    if gateway is None:
        return False
    try:
        gateway.decide((ocr_call if ocr else layout_call)(document))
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
    dpi: int | None = None  # the resolution a forced-OCR page is rendered at (contract 2.4 `PageOcr`); never an image's
    reader: str | None = None  # `ocr`: read by the image parser (an image, or an image file); None: by its shape

    @property
    def reader_kind(self) -> str:
        """Which registered model reads the unit: the image parser (`ocr`) reads images and image files, the
        whole-document parser (`parser`) reads pages."""
        return self.reader or ("ocr" if self.image is not None else "parser")

    def to_json(self) -> dict[str, Any]:
        return {"unit_id": self.unit_id, "pages": list(self.pages), "image": self.image,
                "source_page": self.source_page, "source_name": self.source_name, "ocr": self.ocr,
                "dpi": self.dpi, "reader": self.reader}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "LayoutUnit":
        return cls(data["unit_id"], tuple(data["pages"]), data.get("image"), data.get("source_page"),
                   data.get("source_name"), data.get("ocr", "auto"), data.get("dpi"), data.get("reader"))


def _pages_unit(pages: Sequence[int], ocr: str, dpi: int | None = None) -> LayoutUnit:
    """`dpi` is the resolution the whole-document parser renders the pages at (a model that renders every page takes
    it for all of them; one that renders only for forced OCR, Upstage, takes it with `ocr = force` alone)."""
    return LayoutUnit(f"pages-{pages[0]}-{pages[-1]}", tuple(pages), ocr=ocr, dpi=dpi)


def split(unit: LayoutUnit) -> list[LayoutUnit]:
    """A range read page by page (one bad page no longer takes its neighbours with it)."""
    return [_pages_unit([page], unit.ocr, unit.dpi) for page in unit.pages]


def _area(element: Mapping[str, Any]) -> float:
    box = normalized_box(element)
    return (box.x1 - box.x0) * (box.y1 - box.y0) if box is not None else 0.0


def _is_image(element: Mapping[str, Any]) -> bool:
    return element.get("category") == "image" and bool(element.get("_pdf_image"))


def scanned_pages(specs: Sequence[UnitSpec], content: LocalContent, force_all: bool = False) -> set[int]:
    """Pages that look like pictures of a page: the pre-inspection `image` layer, or an image covering
    `FULL_PAGE_SHARE` of the page. This decides how a page is read (with forced OCR, its images not sent alone), not
    whether its text layer is trusted: that is whether the text is shown (`pdf_pages`, `_ocr_layer`). With every page
    forced to OCR (`force_all`, contract 2.4 `PageOcr`) every page is read that way, whatever it looks like."""
    if force_all:
        return {spec.ordinal for spec in specs if spec.unit_kind == SourceUnitKind.PAGE}
    full = {element["page"] for element in content.elements
            if _is_image(element) and not element.get("_image_suppressed") and _area(element) >= FULL_PAGE_SHARE}
    return {spec.ordinal for spec in specs if spec.unit_kind == SourceUnitKind.PAGE
            and (spec.source_layer == SourceLayer.IMAGE or spec.ordinal in full)}


def unplaced_pages(specs: Sequence[UnitSpec], content: LocalContent) -> set[int]:
    """Pages holding a picture the image parser cannot be given: one the source does not place (inside a form XObject,
    inline, a box that cannot be read), or a scan page with no picture that can be taken out. Whatever else such a
    page holds, that picture is not read without the whole-document parser, which renders the page."""
    notes = {item["page"] for item in content.notes.get("pdf_pages", ()) if item.get("unplaced")}
    drawn = {element["page"] for element in content.elements if _is_image(element)
             and not element.get("_image_suppressed")}
    text = {element.get("page") for element in content.elements if element.get("_origin") == "pdf_text_layer"
            and not element.get("_ocr_layer")}
    return notes | (scanned_pages(specs, content) - drawn - text)


def ocr_pages(specs: Sequence[UnitSpec], content: LocalContent, force_all: bool = False,
              scans_too: bool = False) -> set[int]:
    """Pages whose images are read alone for OCR: neither scanned (the page read is the image read) nor rotated
    (the image's box on the page is not known). Planning and assembly both go by this."""
    rotated = {item["page"] for item in content.notes.get("pdf_pages", ()) if item["rotated"]}
    pages = {spec.ordinal for spec in specs if spec.unit_kind == SourceUnitKind.PAGE}
    return pages - (set() if scans_too else scanned_pages(specs, content, force_all)) - rotated


UNIDENTIFIED = "unidentified-"  # the `image` of a unit for a picture the source could not identify (never read)


def is_unidentified(unit: LayoutUnit) -> bool:
    return unit.image is not None and unit.image.startswith(UNIDENTIFIED)


class InputUnreadable(IndexerError):
    """The unit's payload cannot be given to the OCR, whoever asks and whenever: a property of the source's bytes, which
    the plan records as such (`unreadable`) — apart from a failure to get the payload now (a condition of the attempt)
    and from a failure of the model to read what it was given."""

    def __init__(self, message: str):
        super().__init__("PARSER_INPUT_UNSUPPORTED", message, 422)


def _native_units(content: LocalContent, images: NativeImages) -> list[LayoutUnit]:
    """One unit per distinct picture of an Office or HWP document (by the digest of its bytes), in the order they first
    appear: a picture used many times is read once. A picture the source did not identify has a unit of its own that is
    never read (`is_unidentified`), so it is counted with the others as a picture left unread. Pictures are linked to
    their units by the reference the source gives them, never by the order a reading met them in."""
    by_ref = images.by_ref()
    pictures = local_images(content)
    units = [LayoutUnit(f"image-{image.digest[:16]}", (), image.digest)
             for image in distinct([by_ref[item["_source_ref"]] for item in pictures
                                    if item.get("_source_ref") in by_ref])]
    missing = [item for item in pictures if item.get("_source_ref") not in by_ref]
    return units + [LayoutUnit(f"image-x{number}", (), f"{UNIDENTIFIED}{number}") for number in range(len(missing))]


def plan_units(document_format: DocumentFormat, specs: Sequence[UnitSpec], content: LocalContent,
               range_pages: int, images: NativeImages | None = None, page_ocr: Applied | None = None
               ) -> list[LayoutUnit]:
    """Ranges of consecutive pages that are all scanned or all not (at most `range_pages`), then one unit per
    distinct image drawn on a page that is neither scanned nor rotated (module doc). A document of a native format
    has no pages to read: its units are its pictures alone (`images`: `routes.native_images`). `page_ocr`: how the pages
    are read (contract 2.4). With the whole-document parser (`whole_document`) every page is read by it: forced for
    every page, each with forced OCR (at the `dpi` in force) and no image is sent alone, as for a scan; otherwise
    only the scanned pages are, at that `dpi`. Without it (the default) there is no page unit: what the PDF stores
    as text is read from the source and the image parser reads each image, the page-sized picture of a scan
    included; an image file is one unit for the image parser."""
    if document_format in NATIVE_FORMATS:
        return _native_units(content, images) if images is not None else []
    whole = page_ocr is not None and page_ocr.whole_document
    force_all = whole and page_ocr.force
    dpi = page_ocr.dpi if whole else None
    if document_format in IMAGE_FORMATS:
        return [LayoutUnit("file", (1,), ocr="force" if force_all else "auto") if whole
                else LayoutUnit("file", (1,), reader="ocr")]
    if document_format == DocumentFormat.TIFF:  # an image file, a page at a time: read by the image parser like any
        return [replace(_pages_unit([spec.ordinal], "auto"), reader="ocr")  # other (it takes no whole-document choice)
                for spec in sorted(specs, key=lambda spec: spec.ordinal) if spec.unit_kind == SourceUnitKind.PAGE]
    scanned = scanned_pages(specs, content, force_all)
    units: list[LayoutUnit] = []
    run: list[int] = []
    for page in sorted(spec.ordinal for spec in specs if spec.unit_kind == SourceUnitKind.PAGE) if whole else ():
        if run and (page != run[-1] + 1 or len(run) >= range_pages or (page in scanned) != (run[-1] in scanned)):
            units.append(_pages_unit(run, "force" if run[0] in scanned else "auto", dpi))
            run = []
        run.append(page)
    if run:
        units.append(_pages_unit(run, "force" if run[0] in scanned else "auto", dpi))
    alone = ocr_pages(specs, content, force_all, scans_too=not whole)
    images: dict[str, list[Mapping[str, Any]]] = {}
    for element in content.elements:
        if _is_image(element) and element["page"] in alone and not element.get("_image_suppressed"):
            images.setdefault(element["_asset_id"], []).append(element)
    for digest, placements in images.items():
        first = placements[0]
        units.append(LayoutUnit(f"image-{digest[:16]}", tuple(sorted({item["page"] for item in placements})),
                                digest, first["page"], first["_pdf_image"]))
    return units


# --- one unit --------------------------------------------------------------------------------------------------


def unit_input(path: Path, document_format: DocumentFormat, unit: LayoutUnit,
               images: NativeImages | None = None) -> tuple[bytes, str]:
    """What the unit sends (bytes and format). An image the parsers cannot take is `PARSER_INPUT_UNSUPPORTED`; so is
    a picture of an Office or HWP document that was not kept (over the limits of one image or of all, or not found)."""
    if document_format in NATIVE_FORMATS:
        held = images.data.get(unit.image) if images is not None else None
        if held is None:  # the bytes were not obtained (a condition of this attempt): tried again, never "unreadable"
            raise IndexerError("PICTURE_BYTES_UNAVAILABLE", "원본에서 그림을 꺼내지 못했습니다.", 503, retryable=True)
        prepared = prepare_for_analysis(*held)
        if prepared is None:
            raise InputUnreadable("분석할 수 없는 형식이거나 손상됐거나 너무 큰 그림입니다.")
        return prepared
    if document_format in IMAGE_FORMATS:
        return path.read_bytes(), IMAGE_FORMATS[document_format]
    if document_format == DocumentFormat.TIFF:
        try:
            data = page_png(path, unit.pages[0])
        except TiffError as error:
            raise IndexerError("PARSER_INPUT_UNSUPPORTED", str(error), 422) from error
        if len(data) > MAX_IMAGE_BYTES:
            raise IndexerError("PARSER_INPUT_UNSUPPORTED", "분석할 수 없을 만큼 큰 쪽 이미지입니다.", 422)
        return data, "png"
    try:
        if unit.image is None:
            return pages_pdf(path, unit.pages), "pdf"
        prepared = prepare_for_analysis(*page_image(path, unit.source_page, unit.source_name))
    except PAGE_ERRORS as error:
        raise IndexerError("PARSER_INPUT_UNSUPPORTED", "원본에서 이 부분을 꺼내지 못했습니다.", 422) from error
    if prepared is None:
        raise InputUnreadable("분석할 수 없는 형식이거나 손상됐거나 너무 큰 그림입니다.")
    return prepared


def unit_result(unit: LayoutUnit, parsed: Any, usage: Mapping[str, Any]) -> dict[str, Any]:
    """The parser's answer as the outcome of each page it was asked for (the request is not the unit of results):
    confirmed when the adapter vouches the page was processed, failed when the parser reports it failed, otherwise
    unconfirmed and read again on its own. Which pages an answer accounts for is the adapter's to say
    (`ParseResult.unavailable`); what a confirmed page holds, and how completely, is not decided here (`assemble`).
    Only confirmed pages keep their elements, on source page numbers. An image's elements are kept as returned
    (boxes relative to the image). An answer that confirms no page and fails none, or names pages outside the
    request, is `PARSE_RESPONSE_INVALID` (the unit is read again)."""
    reading = "이미지 분석 결과" if unit.reader_kind == "ocr" else "문서 분석 결과"
    if unit.reader_kind == "ocr" and parsed.incomplete:  # a reading cut short is no reading of the image
        raise IndexerError("PARSE_RESPONSE_INVALID", "이미지 분석 모델이 결과를 모두 돌려주지 않았습니다.", 502)
    count = 1 if unit.image is not None else len(unit.pages)
    elements = []
    for element in parsed.elements:
        page = element.get("page", 1)
        if type(page) is not int or not 1 <= page <= count:
            raise IndexerError("PARSE_RESPONSE_INVALID", f"{reading}의 페이지가 요청한 범위를 벗어났습니다.", 502)
        elements.append(element if unit.image is not None else {**element, "page": unit.pages[page - 1]})
    result = {"unit": unit.to_json(), "provider": parsed.provider, "model": dict(usage)}
    if parsed.text_only:
        result["text_only"] = True
    if unit.image is not None:
        if parsed.incomplete or parsed.unavailable or parsed.terminal_unavailable:
            raise IndexerError("PARSE_RESPONSE_INVALID", "모델이 그림의 결과를 모두 돌려주지 않았습니다.", 502)
        return {**result, "elements": elements, "confirmed_pages": [], "unconfirmed_pages": [], "failed_pages": []}
    source = {number: page for number, page in enumerate(unit.pages, 1)}
    failed = {source[page] for page in parsed.failed if page in source}
    unconfirmed = {source[page] for page in set(parsed.unavailable) | set(parsed.terminal_unavailable)
                   if page in source} - failed
    confirmed = set(unit.pages) - unconfirmed - failed
    if not confirmed and not failed:
        raise IndexerError("PARSE_RESPONSE_INVALID", f"{reading}로 확인된 쪽이 없습니다.", 502)
    return {**result, "elements": [element for element in elements if element["page"] in confirmed],
            "confirmed_pages": sorted(confirmed), "unconfirmed_pages": sorted(unconfirmed),
            "failed_pages": sorted(failed)}


def ocr_call(document: Document) -> ModelCall:
    """The call of one image's OCR (`TaskType.OCR`, the registered OCR model: never the document parser)."""
    return ModelCall(task_type=TaskType.OCR, data_policy=document.data_policy,
                     source_document_ids=(document.document_id,), document_selection=document.model_selection,
                     phase="processing")


def read_unit(gateway: ModelInvoker, document: Document, unit: LayoutUnit, data: bytes, suffix: str, *,
              timeout_seconds: float, call: Any, page_ocr: Applied | None = None) -> dict[str, Any]:
    """One gateway call for the unit (raises the gateway's or the adapter's error). The parser runs `call.send()`
    right before each request goes out (`ParseRequest.before_send`: after the provider's concurrency cap let the call
    through and the request is made). An image is read within the parser's own image timeout when it has one (`image_timeout_seconds`, as for images of Office documents)."""
    with tempfile.TemporaryDirectory(prefix="layout-unit-") as folder:
        path = Path(folder) / f"unit.{suffix}"
        path.write_bytes(data)

        by_ocr = unit.reader_kind == "ocr"

        def parse(adapter):
            # the model the decision picked (a fallback, or the document's own selection, is not the one the OCR in
            # force was checked against): it takes what is in force or the unit is refused, never read another way
            support = getattr(adapter, "page_ocr_support", None)
            if page_ocr is not None and not by_ocr and support is not None:
                problem = support.problem(force=page_ocr.force, dpi=unit.dpi)
                if problem is not None:
                    raise IndexerError(problem[0], problem[1], 422)
            # a model that serves both parsers (a vision model) reads an image its own way
            parser = adapter.image_parser() if by_ocr and hasattr(adapter, "image_parser") else adapter.parser()
            # a model whose dpi is the resolution of forced OCR gets it with the pages forced to OCR and no others
            dpi = None if support is not None and support.dpi_with_forced_ocr_only and unit.ocr != "force" else unit.dpi
            image_limit = getattr(parser, "image_timeout_seconds", None) if by_ocr else None
            request = ParseRequest(path, suffix, ocr=unit.ocr, dpi=dpi,
                                   page_count=1 if unit.image is not None else len(unit.pages),
                                   timeout_seconds=min(timeout_seconds, image_limit) if image_limit else timeout_seconds,
                                   before_send=call.send)
            return parser.parse(request)
        result = gateway.invoke((ocr_call if by_ocr else layout_call)(document), parse)
    return unit_result(unit, result.value, result.usage.to_contract())


# --- assembly --------------------------------------------------------------------------------------------------


def _inside(outer, element: Mapping[str, Any]) -> list[dict[str, float]] | None:
    inner = normalized_box(element)
    if outer is None or inner is None:
        return None
    width, height = outer.x1 - outer.x0, outer.y1 - outer.y0
    x0, x1 = outer.x0 + inner.x0 * width, outer.x0 + inner.x1 * width
    y0, y1 = outer.y0 + inner.y0 * height, outer.y0 + inner.y1 * height
    return [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}]


def _placed(placement: Mapping[str, Any], item: Mapping[str, Any]) -> dict[str, Any]:
    """Page and box of what the OCR found inside an image, in this drawing of the image. An element the OCR gave no
    box is shown at the whole image, marked `_box_of: image`: that box says where to show it, not where it was
    read, so it never counts as the element's place (`_covers_same_area`). A picture of a document without pages
    (Office, HWP) has no box on a page: what it holds is placed where the source places the picture."""
    if placement.get("page") is None:
        return {"page": None, "source_location": placement.get("source_location"),
                "_layout": placement.get("_layout"), "_container": placement.get("_container")}
    inner = None if placement.get("_turned") else _inside(normalized_box(placement), item)
    if inner is not None:
        return {"page": placement["page"], "coordinates": inner}
    return {"page": placement["page"], "coordinates": placement["coordinates"], "_box_of": "image"}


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


def _content_key(element: Mapping[str, Any]) -> tuple | None:
    """Everything the model reads from an element, for telling whether one reading holds anything the other does
    not: a table by its caption and every field of its cells on the normalized grid (position, span, header, header
    direction, text), anything else by its kind and its text in the shared form (`_compact`). None when that cannot
    be told (a table whose markup cannot be placed on a grid)."""
    kind = element.get("category")
    if kind == "table":
        table = first_table((element.get("content") or {}).get("html") or "")
        cells = grid_cells(table) if table is not None else []
        if not cells:
            return None
        caption = table.find("caption")
        return ("table", _compact(caption.get_text(" ")) if caption is not None else "",
                tuple((cell.row, cell.column, cell.rows, cell.columns, cell.header, cell.scope, _compact(cell.text))
                      for cell in cells))
    return kind, _compact(readable_text(element))


def _covers_same_area(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    """Two readings cover the same area of the page: each box holds the other's center. False when either has no box
    of its own (none, or one only shown at its image: where it was read cannot be told)."""
    if first.get("_box_of") or second.get("_box_of"):
        return False
    boxes = normalized_box(first), normalized_box(second)
    if None in boxes:
        return False

    def holds(box, other) -> bool:
        x, y = (other.x0 + other.x1) / 2, (other.y0 + other.y1) / 2
        return box.x0 <= x <= box.x1 and box.y0 <= y <= box.y1
    return holds(boxes[0], boxes[1]) and holds(boxes[1], boxes[0])


def _same_element(reading: Mapping[str, Any], element: Mapping[str, Any]) -> bool:
    """An OCR element is the parser element itself read again only when both hold: the same place in the source
    (`_covers_same_area`, own boxes only) and the same content, everything the model reads from it included
    (`_content_key`). Neither alone is enough: two tables with the same values in different places are two tables,
    and a reading in the same place with anything more (a caption, a header direction, another kind) is kept."""
    key = _content_key(reading)
    return key is not None and key == _content_key(element) and _covers_same_area(reading, element)


@dataclass(frozen=True)
class _Drawn:
    """An image a page draws and what its own OCR came to: `read` (`result`: the OCR's answer, which may hold
    nothing), `failed`, `deferred` (left for a parser that cannot be used), or None (not sent alone: it goes with its
    page)."""
    element: Mapping[str, Any]
    visual_id: str
    outcome: str | None
    result: Mapping[str, Any] | None = None
    is_page: bool = False  # the one picture of its page, covering it: what it says is the page's own text

    def elements(self, *, page_lost: bool, parsed: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
        """The image as elements of its page: the image itself, then what its OCR read, each as the element it is
        (a table stays a table, with its cells). An OCR element that is one of the page read's elements read again
        (`_same_element`: same place and same content) is left out: it adds nothing, and a table read twice must not
        become two datasets. Any other is kept. Unread, the image is a failed or deferred image region."""
        # `_picture`: an individual picture sent alone, read or not, and what was read in it (the quality gate's ratio
        # leaves these out); a picture not sent alone (a page's own scan, a rotated page's image) is the page's
        mark = {"_picture": True} if self.outcome is not None else {}
        # Whether anything that recognizes a table looked at this picture: not when it was not read, or read as
        # text alone. Only its own region carries it (`model_build`).
        looked = self.outcome == "read" and not self.result.get("text_only")
        unsearched = {"_unsearched": True} if self.outcome is not None and not looked else {}
        if self.outcome != "read":
            failed = self.outcome == "failed" or (self.outcome is None and page_lost)
            return [{**_unread(self.element, failed=failed), **mark, **unsearched}]
        readings = figure_reading(self.result["elements"], visual_id=self.visual_id,
                                  asset_id=self.element["_asset_id"], place=lambda item: _placed(self.element, item),
                                  page=self.is_page)
        reader = {"_reader": self.result["provider"]}  # what a reading says is the provider's, whoever read the rest
        return [{**self.element, "_visual_id": self.visual_id, **mark, **unsearched},
                *[{**item, **mark, **reader} for item in readings if not any(_same_element(item, element)
                                                                   for element in parsed)]]


def _source_lines(text: Sequence[Mapping[str, Any]], parsed: Sequence[Mapping[str, Any]]
                  ) -> tuple[list[dict[str, Any]], int, int]:
    """The lines of the visible text layer the parser's answer does not hold, as text elements of the page, with the
    characters of the text layer the answer holds and all of them. A line is held when, in the form two readings of
    the same text share (`_compact`), it appears as it is in the answer's text; the part of the answer it matched is
    not matched again. Nothing that may carry meaning is dropped for the comparison: a line ending in a hyphen is
    held as it is, or as half of a word broken across two lines, when the answer has that word whole (the last word
    of the line without its hyphen joined to the first word of the next, with no space between them in the answer);
    the break hyphen is then not counted as text. A line not held is kept as the file says it."""
    answer = "".join(_compact(readable_text(element)) for element in parsed)
    words = " ".join(" ".join(unicodedata.normalize("NFKC", readable_text(element)).split()) for element in parsed)
    # the lines of the whole page: a block ends where the model says, which may be in the middle of a broken word
    lines = [(at, line) for at, paragraph in enumerate(text)
             for line in (paragraph.get("content") or {}).get("text", "").split("\n") if _compact(line)]
    missing: dict[int, list[str]] = {}
    found, total, index = 0, 0, 0
    while index < len(lines):
        at, line = lines[index]
        compact = _compact(line)
        if compact in answer:
            answer, found, total, index = answer.replace(compact, "", 1), found + len(compact), \
                total + len(compact), index + 1
            continue
        following = lines[index + 1][1] if index + 1 < len(lines) else ""
        joined = compact[:-1] + _compact(following)
        if compact.endswith("-") and following and joined in answer and _broken_word(line, following) in words:
            answer, index = answer.replace(joined, "", 1), index + 2
            found, total = found + len(joined), total + len(joined)
            continue
        missing.setdefault(at, []).append(line)
        total, index = total + len(compact), index + 1
    kept = []
    for at, rest in missing.items():
        element, left = text[at], "\n".join(rest)
        content = {**element["content"], "text": left}
        if element.get("category") == "table" and left != element["content"]["text"]:
            # part of a table is not that table: its markup would bring back what the answer already holds
            element = {key: value for key, value in element.items() if key != "_inferred_structure"}
            element, content = {**element, "category": "table_text"}, {**content, "html": ""}
        kept.append({**element, "content": content})
    return kept, found, total


def _broken_word(line: str, following: str) -> str:
    """The word a line-end hyphen would break: the line's last word without the hyphen, joined to the next line's first
    word."""
    tail = unicodedata.normalize("NFKC", line).split()[-1][:-1]
    head = unicodedata.normalize("NFKC", following).split()[0]
    return tail + head


def _compact(text: str) -> str:
    """Text in the form two readings of it share: Unicode compatibility form (ligatures, circled numbers, full-width
    characters), no soft hyphen, no spacing."""
    return "".join(unicodedata.normalize("NFKC", text).replace("\u00ad", "").split())


def _parsed_page(parsed: Sequence[Mapping[str, Any]], drawn: Sequence[_Drawn], kept: Sequence[Mapping[str, Any]]
                 ) -> list[dict[str, Any]]:
    """A page the parser processed: every element it returned, in its order; each image the page draws with what its
    OCR read (`_Drawn.elements`), right after the parser element it lies in, or at the end (where it lies places
    it, nothing more); then the lines of the text layer the answer does not hold (`kept`). An image not sent alone
    is the page read's to report."""
    after: dict[int | None, list[dict[str, Any]]] = {}
    for image in drawn:
        if image.outcome is None:
            continue
        share, index = max(((_overlap(image.element, element), index) for index, element in enumerate(parsed)),
                           default=(0.0, None))
        after.setdefault(index if share > 0 else None, []).extend(image.elements(page_lost=False, parsed=parsed))
    elements = []
    for index, element in enumerate(parsed):
        elements += [element, *after.get(index, [])]
    return elements + after.get(None, []) + list(kept)


def _line(text: str) -> str:
    """A line in the form that lets a removal rest on it: nothing that can change its meaning is told as the same. Only
    the ways Unicode holds to be one text (canonical composition, never the compatibility form: `10²` is not `102`,
    `①` not `1`), soft hyphens and runs of spacing are folded. Spacing itself is kept: it tells `1 000` from `1000`."""
    return " ".join(unicodedata.normalize("NFC", text).replace("\u00ad", "").split())


def _read_again_lines(layer: Sequence[Mapping[str, Any]], readings: Sequence[Mapping[str, Any]]
                      ) -> dict[int, dict[str, Any] | None]:
    """`layer` (paragraphs keyed `_layer`) without the lines that a whole line of `readings` is, each line of a reading
    standing for one line: what is left of each paragraph, None when nothing is."""
    held = Counter(_line(line) for item in readings for line in readable_text(item).split("\n") if _line(line))
    left: dict[int, dict[str, Any] | None] = {}
    for paragraph in layer:
        kept = []
        for line in (paragraph.get("content") or {}).get("text", "").split("\n"):
            form = _line(line)
            if held[form]:
                held[form] -= 1
            elif form:
                kept.append(line)
        rest = "\n".join(kept)
        if rest != paragraph["content"]["text"]:  # what stays of a layer read again: its place is not known
            paragraph = paragraph | {"_no_flow": True}
        left[paragraph["_layer"]] = {**paragraph, "content": {**paragraph["content"], "text": rest}} if kept else None
    return left


def _local_page(here: Sequence[Mapping[str, Any]], drawn: Sequence[_Drawn], *, lost: bool,
                one_picture: bool = False) -> list[dict[str, Any]]:
    """A page the parser did not read: its local reading, each drawn image with what its OCR came to.

    Text drawn invisibly (`_ocr_layer`) is an earlier OCR of a picture, and the source says neither where it lies nor
    what it was read from, so that a new reading holds the same characters does not make it the same content. It is
    established only when one picture is all the page draws and covers it (`one_picture`) and it was read now: there a
    whole line of the reading that is a layer line replaces it, one for one. Every other line stays: a part of a longer
    value, a line read differently, what another picture or no reading gave."""
    by_element = {id(image.element): image for image in drawn}
    layer = [{**element, "_layer": index} for index, element in enumerate(here) if element.get("_ocr_layer")]
    readings = [item for image in drawn if one_picture and image.outcome == "read"
                for item in image.elements(page_lost=lost)[1:]]
    left = _read_again_lines(layer, readings) if readings else {}
    if readings:  # two readings of one page: only the new one stands in its flow
        left = {index: kept and {**kept, "_no_flow": True} for index, kept in left.items()}
    elements = []
    for index, element in enumerate(here):
        if index in left:
            kept = left[index]
            if kept is not None:
                elements.append({key: value for key, value in kept.items() if key != "_layer"})
            continue
        image = by_element.get(id(element))
        elements += image.elements(page_lost=lost) if image is not None else [element]
    return elements


def reader_of(done: Mapping[str, Mapping]) -> str | None:
    """The provider that read what `done` holds. When more than one did (the default parser changed between attempts),
    all are named: one of them is not made to stand for the others."""
    providers = sorted({result["provider"] for result in done.values()})
    return "+".join(providers) if providers else None


class Assembly(NamedTuple):
    elements: list[dict[str, Any]]
    failed_pages: set[int]
    incomplete_pages: set[int]  # `ParserOutput.incomplete_pages`
    provider: str | None  # the parser's provider; None when nothing was read
    text_recall: float | None  # `ParserOutput.source_text_recall`
    layout_pages: set[int] = frozenset()  # `ParserOutput.layout_pages`


def _unread_picture_note(element: Mapping[str, Any], found) -> list[dict[str, Any]]:
    location = element.get("source_location") or {}
    suffix = (found.suffix if found is not None else "") or element.get("_image_format") or ""
    place = f"({location['sheet']}!{location['cell']})" if location.get("sheet") and location.get("cell") else ""
    return unconverted("picture", "그림", element.get("source_location"), container=element.get("_container"),
                       detail=" ".join(part for part in (str(suffix).upper(), place) if part) or None)


def assemble_native(content: LocalContent, units: Sequence[LayoutUnit], done: Mapping[str, Mapping],
failed: Collection[str], images: NativeImages) -> Assembly:
    """The local reading of an Office or HWP document with what the OCR read in each of its pictures, right after the
    picture, where the source places it (`_Drawn.elements`; a heading in a picture is a paragraph). Every other
    element is the local reading's, unchanged. A picture whose unit was read has its readings; one whose unit failed,
    or that could not be identified in the source, is a failed image region; one left for a parser that cannot be used
    is a deferred one. A picture used many times is read once and its readings are placed at each use."""
    by_digest = {unit.image: unit for unit in units if unit.image is not None}
    by_ref = images.by_ref()
    elements: list[dict[str, Any]] = []
    for element in content.elements:
        if not is_image(element):
            elements.append(element)
            continue
        found = by_ref.get(element.get("_source_ref"))
        unit = by_digest.get(found.digest) if found is not None else None
        outcome = ("failed" if unit is None else "read" if unit.unit_id in done else
                   "failed" if unit.unit_id in failed else "deferred")
        picture = {**element, "_asset_id": found.digest} if found is not None else element
        elements += _Drawn(picture, element["_visual_id"], outcome,
                           done[unit.unit_id] if outcome == "read" else None).elements(page_lost=False)
        if outcome != "read":  # said in the content too, whatever kept it from being read
            elements += _unread_picture_note(element, found)
    return Assembly(elements, set(), set(), reader_of(done), None)


def assemble(content: LocalContent, specs: Sequence[UnitSpec], units: Sequence[LayoutUnit],
             done: Mapping[str, Mapping], failed: Collection[str], images: NativeImages | None = None,
             force_all: bool = False) -> Assembly:
    """The elements of the document, page by page, with three things told apart for each page: whether a parser
    processed it, what content that yielded, and how complete it is.

    - Processed: some answer confirmed the page (`unit_result`), whichever request asked for it (`_parsed_page`).
      Nothing obtained is dropped: the parser's elements, each image's OCR elements, and, on a digital page, the
      lines of the text layer the answer does not hold (`_source_lines`). Such lines make the page incomplete: its
      evidence is reported as not complete (`ParserOutput.incomplete_pages`), and the share of the digital text the
      answer holds is measured (`text_recall`). The digital text is the text the page shows, whatever its images
      cover; text drawn invisible (`_ocr_layer`: an OCR layer over a picture) is not, so it is neither kept nor
      measured against on a processed page. How much of the page an image covers decides how the page is read
      (`scanned_pages`), never which text is trusted.
    - Not processed: the page keeps everything obtained for it, its local reading and the OCR its images have
      (`_local_page`; an image read on another page carries its OCR here too). Asked for and not delivered (an answer
      failed or left it, or its unit failed), it gets a failed page region (its layout, tables and image text were
      not read); when nothing readable at all was obtained for it, it is a failed page. Only ever left for a parser
      that cannot be used, it gets a deferred page region when it has no text of its own.
    An image carries the OCR of its own (read on this page or, the same image, on another) where its box is known
    (not on a rotated page) and nothing else stands for it: on a page whose images are read alone (`ocr_pages`), and
    on a scanned page only when the page read failed (when it succeeded, the page read is the image's read).
    A document of a native format is assembled by its pictures alone (`assemble_native`)."""
    if images is not None:
        return assemble_native(content, units, done, failed, images)
    pages = sorted(spec.ordinal for spec in specs if spec.unit_kind == SourceUnitKind.PAGE) or [1]
    scanned = scanned_pages(specs, content, force_all)
    rotated = {item["page"] for item in content.notes.get("pdf_pages", ()) if item["rotated"]}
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

    def drawn_on(page: int, processed: bool) -> list[_Drawn]:
        own = page not in rotated and (page not in scanned or not processed)  # module doc: where an image's OCR goes
        found = []
        pictures = [element for element in local.get(page, []) if _is_image(element)]
        shown = any(element.get("_origin") == "pdf_text_layer" and not element.get("_ocr_layer")
                    for element in local.get(page, []))  # then a picture behind it is not the page's text
        is_page = not shown and len(pictures) == 1 and _area(pictures[0]) >= FULL_PAGE_SHARE
        for element in local.get(page, []):
            if not _is_image(element) or element.get("_image_suppressed"):
                continue
            unit = images.get(element["_asset_id"]) if own else None
            outcome = (None if unit is None else "read" if unit.unit_id in done else
                       "failed" if unit.unit_id in failed else "deferred")
            found.append(_Drawn(element, f"p{page}-i{len(found) + 1}", outcome,
                                done[unit.unit_id] if outcome == "read" else None, is_page))
        return found

    unreachable = unplaced_pages(specs, content)
    elements: list[dict[str, Any]] = []
    failed_pages: set[int] = set()
    incomplete: set[int] = set()
    layout_read: set[int] = set()
    found, words = 0, 0
    for page in pages:
        result = confirmed.get(page)
        here, drawn = local.get(page, []), drawn_on(page, processed=result is not None)
        text = [element for element in here if element.get("_origin") == "pdf_text_layer"]
        if result is not None:
            if not result.get("text_only"):
                layout_read.add(page)
            parsed = [{**item, "_reader": result["provider"]} for item in result["elements"]
                      if item["page"] == page]
            shown = [element for element in text if not element.get("_ocr_layer")]  # the page's digital text
            kept, hit, total = _source_lines(shown, parsed)
            if parsed:  # where among the parser's elements these lines stand is not known
                kept = [{**line, "_no_flow": True} for line in kept]
            elements += _parsed_page(parsed, drawn, kept)
            found, words = found + hit, words + total
            if kept:
                incomplete.add(page)
            continue
        requests = asked.get(page, [])
        lost = any(unit_id in done or unit_id in failed for unit_id in requests)  # asked for, not delivered
        pictures = [element for element in here if _is_image(element)]
        one_picture = page not in unreachable and len(pictures) == 1 and _area(pictures[0]) >= FULL_PAGE_SHARE
        kept = _local_page(here, drawn, lost=lost, one_picture=one_picture)
        elements += kept  # whatever happened to the page, what was obtained for it stays
        whole = {"page": page, "category": "image", "content": _EMPTY, "coordinates": _WHOLE_PAGE}
        if lost and not any(has_content(element) for element in kept
                            if not element.get("_failed") and not element.get("_deferred")):
            failed_pages.add(page)  # nothing readable at all was obtained for it
        elif lost:
            elements.append(_unread(whole, failed=True, scope="page"))
        elif requests and not text:
            elements.append(_unread(whole, failed=False, scope="page"))
        elif requests and notes.get(page, {}).get("unplaced"):
            elements.append(_unread({"page": page, "category": "image", "content": _EMPTY}, failed=False))
        elif not requests and page in unreachable:
            # no page unit (the default reading) and a picture the image parser cannot be given: it stays visible as
            # not read, whatever else the page holds (`unplaced_pages`)
            if text or drawn:
                elements.append(_unread({"page": page, "category": "image", "content": _EMPTY}, failed=False))
            else:
                elements.append(_unread(whole, failed=False, scope="page"))
    return Assembly(elements, failed_pages, incomplete, reader_of(done), found / words if words else None,
                    layout_read)
