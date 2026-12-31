"""Reading parser output into source-unit-placed blocks (the input of model construction).

The input is the element list the existing parsing adapters produce (`ParseResult.elements`: Upstage,
PaddleOCR-VL and the native DOCX/PPTX/XLSX/HWP/HWPX extraction) with the page outcome of the parse. Each element
becomes one `Block`: its normalized content kind, readable text, source unit and position. Content reading is
the PoC `chunking.normalize_elements` logic (now in `element_types.html_content`); the unit and position mapping
follows the location kinds those adapters emit (`page`/`coordinates`, `source_location` of kind `xlsx_cell`,
`xlsx_range`, `csv_range`, `pptx_slide`, `hwpx_section`, `hwp_paragraph`, `docx_block`).

Source units (3.2) must be complete. When the caller (pre-inspection) passes `units`, that list is used and
blocks are placed on it; otherwise units are derived from the page count, the failed pages and the
units the blocks name, which cannot see sheets or slides without content.
"""
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId
from indexer.contract.documents import DocumentFormat
from indexer.contract.enums import (
    ParagraphBounds,
    RouteId,
    SourceLayer,
)
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import BoundingBox, Origin
from indexer.element_types.html_content import block_text, figure_text, first_table, parse_html, readable
from indexer.element_types.identity import bbox_position, text_position

PAGE_FORMATS = {DocumentFormat.PDF, DocumentFormat.JPEG, DocumentFormat.PNG, DocumentFormat.TIFF}
CONVERTED_FORMATS = {DocumentFormat.DOC, DocumentFormat.XLS, DocumentFormat.PPT}
NATIVE_ORIGINS = {"native_extraction", "native_image", "pdf_text_layer"}
VISUAL_ORIGINS = {"visual_analysis", "visual_description"}
FIGURE_KINDS = {"figure", "chart", "image"}
# `_deferred` marks of a placeholder element: a whole page, or the images of a page, a parser has to read.
DEFERRED_SCOPES = {"page", "image"}
# `_failed` marks the same scopes when a parser was asked to read them and failed for good.
_CELL = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
_HWPX_SECTION = re.compile(r"^Contents/section(\d+)\.xml$")
_HEADING = re.compile(r"^h[1-6]$")


def default_source_layer(document_format: DocumentFormat) -> SourceLayer:
    """Unit source layer when pre-inspection did not report one. Page formats read by a layout parser are
    treated as recognized images: a text layer is a pre-inspection finding, not assumed."""
    if document_format in PAGE_FORMATS:
        return SourceLayer.IMAGE
    if document_format in CONVERTED_FORMATS:
        return SourceLayer.CONVERTED
    if document_format in {DocumentFormat.HTML, DocumentFormat.MARKDOWN, DocumentFormat.EML, DocumentFormat.MSG}:
        return SourceLayer.MARKUP
    return SourceLayer.NATIVE_STRUCTURE


@dataclass(frozen=True)
class UnitSpec:
    """One source unit from pre-inspection (or derived): kind, 1-based source order, label and layer."""
    unit_kind: SourceUnitKind
    ordinal: int
    label: str | None = None
    source_layer: SourceLayer | None = None

    def __post_init__(self):
        object.__setattr__(self, "unit_kind", SourceUnitKind(self.unit_kind))
        if self.source_layer is not None:
            object.__setattr__(self, "source_layer", SourceLayer(self.source_layer))
        if type(self.ordinal) is not int or self.ordinal < 1:
            raise ValueError("source unit ordinal starts at 1 (contract 3.2)")


@dataclass(frozen=True)
class ParserOutput:
    document_id: DocumentId
    format: DocumentFormat
    provider: str
    elements: Sequence[Mapping[str, Any]]
    page_count: int | None = None
    failed_pages: frozenset[int] = frozenset()
    units: Sequence[UnitSpec] | None = None
    # Evidence kinds the source file structurally cannot hold (`routes.local.absent_kinds`): their coverage is
    # `may_contain = no` instead of undecided.
    absent_kinds: frozenset[str] = frozenset()
    # The content was read from a converted legacy source (contract 3.6 `format_conversion`); `format` is the one
    # it was read in.
    converted: bool = False
    # How much of the digital text layer of the pages a parser read is in what it returned (characters, 0-1); None
    # when no such page has a digital text layer. A measure of completeness, not a condition of success (quality report).
    source_text_recall: float | None = None
    # Pages a parser processed whose answer does not hold all of their text layer: read, but not completely. Their
    # evidence is never complete (a table the answer does not show may still be there).
    incomplete_pages: frozenset[int] = frozenset()
    # Pages a parser that recognizes layout read whole. Only there is a kind it did not return absent: a page read
    # from its text layer, by its pictures alone or by a text-only OCR was not looked at for tables.
    layout_pages: frozenset[int] = frozenset()
    # The whole-document parser was chosen to read the document (2.4), whether or not it delivered any page.
    whole_document_parser: bool = False
    # The parser that read parts of a document read from its source (the pictures of an Office or HWP document):
    # what it read is its reading, not the source's own statement (`ingestion.table_sources`). None when none did.
    parser_provider: str | None = None


@dataclass
class Block:
    """One parser element placed on a source unit."""
    index: int
    kind: str  # normalized parser category: heading, paragraph, table, figure, chart, image, caption, ...
    text: str
    html: str
    unit: UnitSpec
    origin: Origin
    route: RouteId
    position: dict[str, Any]
    bbox: BoundingBox | None = None
    page_number: int | None = None
    sheet_name: str | None = None
    a1_range: str | None = None
    slide_number: int | None = None
    paragraph_path: list[int] | None = None
    heading_level: int | None = None
    heading_level_origin: str | None = None
    heading_explicit: bool = False
    parser_label: str | None = None
    paragraph_bounds: ParagraphBounds | None = ParagraphBounds.UNSTATED  # None: its place in the flow is unknown
    asset_id: str | None = None
    excluded: bool = False
    deferred: str | None = None  # `page` | `image`: content left for a parser that could not be used (3.5)
    failed: str | None = None  # `page` | `image`: content a parser was asked to read and could not (3.5 `failed`)
    input_hash: str = ""
    # An individual picture sent alone for OCR (`_picture`), read or not, or what was read in it: a supplement to the
    # document's content that the quality gate's ratio leaves out. A page read whole, a page's own scan image, and a
    # document that is itself an image file are not.
    picture: bool = False
    # A label that names the source's structure (`_structural`: a slide's number, a sheet's name): it says where,
    # not what, so it is neither a region of evidence nor extracted content.
    structural: bool = False
    notice: bool = False  # `_notice`: the system's own words (`Element.purpose`)
    # `_unsupported`: left unread because nothing reads it, and the evidence kinds what it holds may be
    unsupported: bool = False
    unread_kinds: tuple[str, ...] = ()
    unsearched: bool = False  # a picture nothing that recognizes a table looked at (`_unsearched`)
    # The provider that read this block (`_reader`), when a parser did; the one the document's own reading gives otherwise.
    reader: str | None = None

    @property
    def unread(self) -> bool:
        """No element is built: excluded by the image policy, left for a parser, or failed by it."""
        return self.excluded or self.deferred is not None or self.failed is not None


def normalized_box(raw: Mapping[str, Any]) -> BoundingBox | None:
    """Normalized box from Upstage-style relative points or PaddleOCR-VL pixel boxes with the page size."""
    coordinates = raw.get("coordinates")
    try:
        if isinstance(coordinates, list) and coordinates and all(isinstance(p, Mapping) for p in coordinates):
            xs = [float(point["x"]) for point in coordinates]
            ys = [float(point["y"]) for point in coordinates]
            box = (min(xs), min(ys), max(xs), max(ys))
        elif (isinstance(coordinates, list) and len(coordinates) == 4 and raw.get("_page_width")
              and raw.get("_page_height")):
            width, height = float(raw["_page_width"]), float(raw["_page_height"])
            x0, y0, x1, y1 = (float(value) for value in coordinates)
            box = (x0 / width, y0 / height, x1 / width, y1 / height)
        else:
            return None
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    x0, y0, x1, y1 = (min(max(value, 0.0), 1.0) for value in box)
    if x1 <= x0 or y1 <= y0:
        return None
    return BoundingBox(x0=x0, y0=y0, x1=x1, y1=y1)


def _origin(raw: Mapping[str, Any]) -> tuple[Origin, RouteId]:
    origin = raw.get("_origin")
    if raw.get("_inferred_structure"):  # the file's characters in a grid a model worked out (a PDF table)
        return Origin.INFERRED, RouteId.TABLE_GEOMETRY
    if origin in NATIVE_ORIGINS:
        return Origin.SOURCE, RouteId.NATIVE_EXTRACTION
    if origin in VISUAL_ORIGINS:
        return Origin.MODEL_GENERATED, RouteId.IMAGE_DESCRIPTION
    return Origin.PARSER, RouteId.LAYOUT_ANALYSIS


def _content(raw: Mapping[str, Any]) -> tuple[str, str, str, int | None, bool]:
    """(kind, text, html, heading level, heading level stated by the parser) — `normalize_elements` rules."""
    content = raw.get("content")
    if not isinstance(content, Mapping):
        raise TypeError("parser element content must be an object")
    html = content.get("html") or ""
    provider_text = content.get("text") or ""
    soup = parse_html(html)
    kind = raw.get("category") if isinstance(raw.get("category"), str) else "other"
    heading_tag = soup.find(_HEADING)
    if kind in FIGURE_KINDS:
        text = figure_text(html, provider_text)
    elif soup.find("table") is not None:
        text = readable(soup)
    else:
        text = block_text(html, provider_text)
    if kind.startswith("heading") or heading_tag is not None:
        subtype = raw.get("sub_category")
        level = (int(subtype[1]) if isinstance(subtype, str) and re.fullmatch(r"h[1-6]", subtype)
                 else int(heading_tag.name[1]) if heading_tag is not None
                 else int(kind[-1]) if re.fullmatch(r"heading[1-6]", kind) else 1)
        explicit = bool(raw.get("_heading_explicit"))
        return "heading", text.strip(), html, level, explicit
    if kind == "table" and first_table(html) is None and not text.strip():
        text = provider_text.strip()
    return kind, text.strip(), html, None, False


def readable_text(raw: Mapping[str, Any]) -> str:
    """A parser element's text as every block reads it (`_content`: from its markup or its text; a table's cells)."""
    try:
        return _content(raw)[1]
    except TypeError:
        return ""


def has_content(raw: Mapping[str, Any]) -> bool:
    """Whether a parser element carries content once read like every block. A figure without text carries none: it
    says an image is there, not what it holds."""
    try:
        kind, text, html, _, _ = _content(raw)
    except TypeError:
        return False
    return bool(text) or (kind == "table" and first_table(html) is not None)


class _Units:
    """Unit placement: the given unit list, or units derived from the blocks in source order."""

    def __init__(self, output: ParserOutput):
        self.output = output
        layer = default_source_layer(output.format)
        self.given_units = [spec if spec.source_layer else replace(spec, source_layer=layer)
                            for spec in output.units or ()]
        self.given = {(spec.unit_kind, spec.ordinal): spec for spec in self.given_units}
        self.by_label = {(spec.unit_kind, spec.label): spec for spec in self.given_units if spec.label}
        self.derived: dict[tuple[SourceUnitKind, int], UnitSpec] = {}
        self.sheets: dict[str, int] = {}

    def unit(self, kind: SourceUnitKind, ordinal: int | None = None, label: str | None = None) -> UnitSpec:
        if ordinal is None:  # sheets: by name, in order of first appearance unless the unit list names them
            if (kind, label) in self.by_label:
                return self.by_label[kind, label]
            if self.output.units is not None:
                raise ValueError("parser output names source units missing from the pre-inspection unit list")
            ordinal = self.sheets.setdefault(label, len(self.sheets) + 1)
        if (kind, ordinal) in self.given:
            return self.given[kind, ordinal]
        layer = default_source_layer(self.output.format)
        return self.derived.setdefault((kind, ordinal), UnitSpec(kind, ordinal, label, layer))

    def all(self) -> list[UnitSpec]:
        if self.output.units is not None:
            if self.derived:
                raise ValueError("parser output names source units missing from the pre-inspection unit list")
            return sorted(self.given_units, key=lambda spec: (list(SourceUnitKind).index(spec.unit_kind),
                                                               spec.ordinal))
        if self.output.format in PAGE_FORMATS:
            pages = set(range(1, (self.output.page_count or 0) + 1))
            pages |= set(self.output.failed_pages)
            for page in pages:
                self.unit(SourceUnitKind.PAGE, page)
        return sorted(self.derived.values(), key=lambda spec: (list(SourceUnitKind).index(spec.unit_kind),
                                                                 spec.ordinal))


def _place(raw: Mapping[str, Any], units: _Units, output: ParserOutput) -> dict[str, Any] | None:
    """Unit and location fields of one element; None when it names no unit (placed by its neighbours)."""
    page = raw.get("page")
    if type(page) is int and page > 0:
        return {"unit": units.unit(SourceUnitKind.PAGE, page), "page_number": page}
    location = raw.get("source_location")
    location = location if isinstance(location, Mapping) else {}
    kind = location.get("kind")
    if kind in {"xlsx_cell", "xlsx_range"} and isinstance(location.get("sheet"), str):
        sheet = location["sheet"]
        cells = [location.get("cell")] if kind == "xlsx_cell" else [location.get("start"), location.get("end")]
        a1 = ":".join(cells) if all(isinstance(cell, str) and _CELL.match(cell) for cell in cells) else None
        return {"unit": units.unit(SourceUnitKind.SHEET, label=sheet), "sheet_name": sheet, "a1_range": a1,
                "structure": {"sheet": sheet, "a1": a1}}
    if kind == "csv_range" and all(isinstance(location.get(key), str) and _CELL.match(location[key])
                                   for key in ("start", "end")):
        a1 = f"{location['start']}:{location['end']}"  # rows and columns of the file, as A1 ranges count
        return {"unit": units.unit(SourceUnitKind.WHOLE_FILE, 1), "a1_range": a1, "structure": {"a1": a1}}
    if kind == "pptx_slide" and type(location.get("slide")) is int and location["slide"] > 0:
        return {"unit": units.unit(SourceUnitKind.SLIDE, location["slide"]), "slide_number": location["slide"]}
    if kind == "hwpx_section" and isinstance(location.get("section"), str):
        match = _HWPX_SECTION.match(location["section"])
        if match:
            return {"unit": units.unit(SourceUnitKind.SECTION, int(match.group(1)) + 1, location["section"])}
    if kind == "hwp_paragraph" and type(location.get("section")) is int and type(location.get("paragraph")) is int:
        section, paragraph = location["section"], location["paragraph"]
        return {"unit": units.unit(SourceUnitKind.SECTION, section + 1), "paragraph_path": [section, paragraph],
                "structure": {"paragraph": [section, paragraph]}}
    if kind == "docx_block" and type(location.get("block")) is int:
        return {"unit": units.unit(SourceUnitKind.WHOLE_FILE, 1), "structure": {"block": location["block"]}}
    if output.format in PAGE_FORMATS:
        return None
    if output.format in {DocumentFormat.XLSX, DocumentFormat.PPTX, DocumentFormat.HWPX, DocumentFormat.HWP}:
        return None
    return {"unit": units.unit(SourceUnitKind.WHOLE_FILE, 1)}


def read_blocks(output: ParserOutput) -> tuple[list[UnitSpec], list[Block]]:
    """Blocks in parser (reading) order and the complete source unit list."""
    units = _Units(output)
    pending: list[tuple[int, Mapping[str, Any], dict[str, Any] | None]] = []
    for index, raw in enumerate(output.elements):
        if not isinstance(raw, Mapping):
            raise TypeError("parser element must be an object")
        pending.append((index, raw, _place(raw, units, output)))
    placed = [place for _, _, place in pending]
    blocks: list[Block] = []
    for index, raw, place in pending:
        if place is None:
            # Elements without a unit (an XLSX sheet title, a PPTX shape without location) belong to the unit
            # of the next placed element, else the previous one; a document without any falls back to one unit.
            following = next((p for p in placed[index + 1:] if p is not None), None)
            previous = next((p for p in reversed(placed[:index]) if p is not None), None)
            neighbour = following or previous
            place = {"unit": neighbour["unit"]} if neighbour else {
                "unit": units.unit(SourceUnitKind.PAGE if output.format in PAGE_FORMATS
                                   else SourceUnitKind.WHOLE_FILE, 1)}
        kind, text, html, level, explicit = _content(raw)
        origin, route = _origin(raw)
        if output.converted and route == RouteId.NATIVE_EXTRACTION:
            route = RouteId.FORMAT_CONVERSION
        bbox = normalized_box(raw)
        asset_id = raw.get("_asset_id") if isinstance(raw.get("_asset_id"), str) else None
        if bbox is not None:
            position = bbox_position(bbox)
        elif place.get("structure"):
            position = {"structure": place["structure"]}
        elif asset_id:
            position = {"image": asset_id}
        else:
            position = text_position(text or html)
        heading_origin = raw.get("_heading_origin")
        level_origin = ("inferred" if heading_origin == "inferred" else
                        "source" if origin == Origin.SOURCE else "parser") if kind == "heading" else None
        block = Block(
            index=index, kind=kind, text=text, html=html, unit=place["unit"], origin=origin, route=route,
            position=position, bbox=bbox, page_number=place.get("page_number"), sheet_name=place.get("sheet_name"),
            a1_range=place.get("a1_range"), slide_number=place.get("slide_number"),
            paragraph_path=place.get("paragraph_path"), heading_level=level, heading_level_origin=level_origin,
            # only a reading of the source's own structure says where a paragraph starts and ends
            paragraph_bounds=None if raw.get("_no_flow")
            else ParagraphBounds.STATED if raw.get("_origin") == "native_extraction" else ParagraphBounds.UNSTATED,
            heading_explicit=explicit, parser_label=raw.get("_source_label") if isinstance(
                raw.get("_source_label"), str) else None,
            asset_id=asset_id, excluded=bool(raw.get("_image_suppressed")),
            deferred=raw["_deferred"] if raw.get("_deferred") in DEFERRED_SCOPES else None,
            failed=raw["_failed"] if raw.get("_failed") in DEFERRED_SCOPES else None,
            picture=bool(raw.get("_picture")), structural=bool(raw.get("_structural")),
            notice=bool(raw.get("_notice")), unread_kinds=tuple(raw.get("_unread_kinds") or ()),
            unsupported=bool(raw.get("_unsupported")),
            unsearched=bool(raw.get("_unsearched")),
            reader=raw["_reader"] if isinstance(raw.get("_reader"), str) else None)
        block.input_hash = canonical_hash({"html": html, "text": (raw.get("content") or {}).get("text") or "",
                                           "asset": asset_id})
        blocks.append(block)
    return units.all(), blocks


def output_to_json(output: ParserOutput) -> dict[str, Any]:
    """The reading as it is stored with a generation, so a review (3.16) builds on it without parsing again."""
    data = {field.name: getattr(output, field.name) for field in fields(output)}
    for name in ("failed_pages", "absent_kinds", "incomplete_pages", "layout_pages"):
        data[name] = sorted(data[name])
    data["elements"] = [dict(element) for element in output.elements]
    data["format"] = output.format.value
    data["units"] = None if output.units is None else [
        {**asdict(unit), "unit_kind": unit.unit_kind.value,
         "source_layer": getattr(unit.source_layer, "value", unit.source_layer)} for unit in output.units]
    return data


def output_from_json(data: Mapping[str, Any]) -> ParserOutput:
    values = dict(data)
    for name in ("failed_pages", "absent_kinds", "incomplete_pages", "layout_pages"):
        values[name] = frozenset(values[name])
    values["format"] = DocumentFormat(values["format"])
    if values["units"] is not None:
        values["units"] = [UnitSpec(**{**unit, "unit_kind": SourceUnitKind(unit["unit_kind"]),
                                       "source_layer": unit["source_layer"] and SourceLayer(unit["source_layer"])})
                           for unit in values["units"]]
    return ParserOutput(**values)
