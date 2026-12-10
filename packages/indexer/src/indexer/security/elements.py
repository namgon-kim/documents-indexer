"""The check items of the document model: what an assessment covers and what a provision check asks (contract
3.13 판별 여부와 재사용, 4.9 공통 제공 전 판별; #61).

Three things are kept apart (#61 review N05–N08, N05-1):

- the target (`AssessmentItem`, its `AssessmentSubject`): what an assessment record is about — an element, a table
  block, a generated text, a unit label — and its content hash, which only tells a change of that target. It is
  also the scope of a judgment (the user's decision of 2026-12-10): a combination within a target is judged (the
  rows of one table block together), one across targets is not;
- the judgment unit (`judgment_units`): what is never cut — a target other than a table block is one unit; a table
  block is one unit per row, each row with what it is read with (below). A target goes to the model whole; only a
  target larger than one model call is carried in parts, which are whole units;
- the model call (`security.gateway_assessor`): whole targets, or the parts of a larger one, packed within the
  model's input; its size never decides a target's size or whether it can be judged.

A target sent whole has the result of that judgment. A target judged in parts is `sensitive` when a part is (a
combination can only be more restrictive); otherwise the combination across its parts was not judged, and its
assessment fails rather than being settled from the parts.

Every path builds its items here, so the same content at the same place is the same item: the upload assessment
(over a model built from the locally read content), the extraction assessment (over the generation it publishes)
and every provision check (search hits, read views, relations, query results, table cards, citations, the
document API). What is provided is an element of the document model, so an item is made from an element:

- an element other than a table: one `body_text` item of its text (none when the text is empty);
- a table: `table_value` items of its cells in blocks of `TABLE_BLOCK_ROWS` rows (`table_block_items`). A block
  is one target: the table's element and its rows (`AssessmentSubject.element_range`), so the blocks of one table
  never replace each other and a block's identity does not depend on its content (#61 review R02). A cell gives
  its shown text and, when it differs, the value stored with it (`TableCell`), for values and headers alike
  (#61 review N03). A row is read with what applies to it, by the rows and columns each cell occupies (its spans;
  #61 review N07), as the table's structure marks headers (the cells layer's header flag, an element cell's
  `is_header`; never guessed here): a row whose occupying cells — its own and those reaching into it from earlier
  rows — are all headers is a column header row (#61 review N07-1), and consecutive ones a band that heads the
  rows below it until the next band; a row's column headers are the band's cells over the
  columns its cells occupy; a cell from an earlier row that reaches into the row (a row header or a merged value
  spanning rows) is read with it. A block keeps the band and the reaching cells in force where it starts
  (`_Structure`), so a row reads the same whichever block holds it. A table has one reading as targets: the cells
  its dataset stores when it gets one (the upload assessment reads the same grids), else its element's cells
  (#61 review R02-1);
- a dataset table: its items are made from the cells its dataset stores — the cells layer the builder writes,
  each cell's shown text and stored value, the values its SQL views serve (#61 review R03) — while the builder
  writes them (`TableItems`, one block at a time, #61 review R09), and recorded with the element
  (`TableExtension.check_items`, hashes only), since the element keeps only some of its cells. They cover every
  row and every part of a table merged across pages; whatever is derived from the table (a query result, a
  card's values, a range of cells, its summary text) depends on that content and is checked by these items, never
  by an item of its own. A dataset table element without them (or with none) was published before they existed:
  its items are one item that is never assessed (`needs_reprocess`), so it is not provided until the document is
  reprocessed (#61 review R10);
- a text generated from the document (a section summary, the document overview) is a target of its own
  (`generated_text_item`) and depends on the elements it was made from: a provision of it checks them too
  (`tools.read`), they are never its targets (#61 review R02-1);
- a source unit's label (an XLSX sheet name, an HWP/HWPX section label) is content too (`unit_label_item`).

The range of an item is where its content lies (the element's first location; `source_range_key` leaves out fields
without a value); which target it is, is its subject (`contract.values.AssessmentSubject`): contents that share a
location — the paragraphs of a DOCX file, whose locations are the whole file — are separate targets.
"""
from collections.abc import Callable, Iterable, Mapping, Sequence
from itertools import groupby
from typing import Any, NamedTuple

from indexer.contract.common import ElementId
from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableCheckItem, TableExtension
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import AssessmentSubject, ElementRange, RowRange, SourceLocation, SourceRange
from indexer.security.items import AssessmentItem, assessment_value, make_item

# Rows of one table block: a block is one assessment target whatever its content (its rows are its identity); each
# row is a judgment unit of its own (module doc).
TABLE_BLOCK_ROWS = 50


class TableCell(NamedTuple):
    """One cell of a table as its dataset's cells layer (or its element) holds it."""
    row: int
    col: int
    row_span: int
    col_span: int
    text: str
    raw: str | None  # the stored value, when it differs from the text
    header: bool  # a header cell as the table's structure marks it


# The hash of the one item of a dataset table published before its check items (`needs_reprocess`): never
# recorded by any assessment, so its table is withheld until the document is reprocessed.
UNASSESSED_TABLE = "unassessed:dataset-table-without-check-items"


def location_range(location: SourceLocation) -> SourceRange:
    return SourceRange(document_id=location.document_id, source_unit_ids=[location.source_unit_id],
                       source_locations=[location])


def block_range(block: int) -> ElementRange:
    """The rows of block `block` (from 0)."""
    first = block * TABLE_BLOCK_ROWS
    return ElementRange(kind="row_range", row_range=RowRange(start_row=first, end_row=first + TABLE_BLOCK_ROWS - 1))


def element_subject(element_id: ElementId, element_range: ElementRange | None = None) -> AssessmentSubject:
    return AssessmentSubject(kind="element", element_id=element_id, element_range=element_range)


def _columns(cells: Iterable[TableCell]) -> set[int]:
    """The columns the cells occupy (their column spans)."""
    return {col for cell in cells for col in range(cell.col, cell.col + max(1, cell.col_span))}


def _last_row(cell: TableCell) -> int:
    return cell.row + max(1, cell.row_span) - 1


class _Structure:
    """What the rows of a table are read with, as they come in order (module doc): the band of column headers in
    force (and whether the last row read was a header row, so a next one extends it), and the cells of earlier
    rows that reach into the rows to come (a row header, a merged value)."""

    def __init__(self, band: Sequence[TableCell] = (), band_open: bool = False, reaching: Sequence[TableCell] = ()):
        self.band, self.band_open, self.reaching = list(band), band_open, list(reaching)

    def reaching_into(self, row: int) -> list[TableCell]:
        return [cell for cell in self.reaching if cell.row < row <= _last_row(cell)]

    def header_row(self, row: int, cells: Sequence[TableCell]) -> bool:
        """Whether `row` is a column header row: every cell that occupies it is a header — its own cells and the
        cells reaching into it from earlier rows (#61 review N07-1). A row whose own cells are headers only while
        a merged value from above fills the rest of it (a row header beside a value spanning rows) is a row of
        values."""
        return bool(cells) and all(cell.header for cell in [*cells, *self.reaching_into(row)])

    def context(self, row: int, cells: Sequence[TableCell]) -> tuple[list[TableCell], list[TableCell]]:
        """(column headers, reaching cells) of `row`: the cells reaching into it from above, and the band's cells
        over the columns its own and reaching cells occupy (a header row continuing a band reads the band above)."""
        reaching = self.reaching_into(row)
        columns = _columns([*cells, *reaching])
        band = self.band if not self.header_row(row, cells) or self.band_open else []
        return [cell for cell in band if _columns([cell]) & columns], reaching

    def advance(self, row: int, cells: Sequence[TableCell]) -> None:
        if self.header_row(row, cells):  # a column header row
            self.band = [*self.band, *cells] if self.band_open else list(cells)
            self.band_open = True
        elif cells:
            self.band_open = False
        self.reaching = [cell for cell in [*self.reaching, *cells] if _last_row(cell) > row]


def _block_item(location: SourceLocation, block: int, cells: Sequence[TableCell], element_id: ElementId,
                start: _Structure) -> AssessmentItem:
    """A block's item: its cells (the data) and, apart, what is in force where it starts — the band over the columns
    the block occupies and the cells reaching into it (the context) — all in its hashed value."""
    ordered = sorted(cells, key=lambda cell: (cell.row, cell.col))
    first = ordered[0].row
    reaching = [cell for cell in start.reaching if _last_row(cell) >= first]
    columns = _columns([*ordered, *reaching])
    band = [cell for cell in start.band if _columns([cell]) & columns]
    return make_item(location_range(location), EvidenceKind.TABLE_VALUE,
                     assessment_value(EvidenceKind.TABLE_VALUE, table_cells=ordered,
                                      table_context={"band": band, "band_open": start.band_open and bool(band),
                                                     "reaching": reaching}),
                     subject=element_subject(element_id, block_range(block)))


class TableItems:
    """A table's check items made from its cells as they come, in row order (module doc): each block's item, with
    its content, goes to `emit` as soon as the cells move past the block, so a streamed table is never held whole
    (#61 review R09). Only what is in force is kept between blocks (`_Structure`), never every header seen
    (#61 review R09-3). `close` gives the items without their content, as the element records them."""

    def __init__(self, location: SourceLocation, element_id: ElementId,
                 emit: Callable[[AssessmentItem], None] = lambda item: None):
        self._location, self._emit, self._element_id = location, emit, element_id
        self._block: int | None = None
        self._cells: list[TableCell] = []
        self._items: list[AssessmentItem] = []
        self._row: list[TableCell] = []  # the row being read
        self._structure = _Structure()
        self._start = _Structure()  # what is in force where the current block starts

    def add(self, row: int, col: int, row_span: int, col_span: int, text: str | None, raw: str | None,
            header: bool = False) -> None:
        if self._row and row < self._row[0].row:
            raise ValueError("table cells must come in row order")
        if self._row and row != self._row[0].row:
            self._finish_row()
        block = row // TABLE_BLOCK_ROWS
        if self._block is not None and block != self._block:
            self._flush()
        if self._block != block:
            self._block = block
            self._start = _Structure(self._structure.band, self._structure.band_open, self._structure.reaching)
        cell = TableCell(row, col, max(1, row_span or 1), max(1, col_span or 1), text or "",
                         None if raw is None or raw == (text or "") else str(raw), bool(header))
        self._row.append(cell)
        self._cells.append(cell)

    def _finish_row(self) -> None:
        if self._row:
            self._structure.advance(self._row[0].row, self._row)
        self._row = []

    def _flush(self) -> None:
        if self._block is not None and self._cells:
            item = _block_item(self._location, self._block, self._cells, self._element_id, self._start)
            self._emit(item)
            self._items.append(without_content(item))
        self._cells = []

    def close(self, caption: str | None = None) -> list[AssessmentItem]:
        self._finish_row()
        self._flush()
        self._block = None
        if caption:
            item = caption_item(self._location, caption, self._element_id)
            self._emit(item)
            self._items.append(without_content(item))
        return list(self._items)


def table_block_items(location: SourceLocation, element_id: ElementId, cells: Iterable[TableCell]
                      ) -> list[AssessmentItem]:
    """The items of a table held whole (an element's cells, a grid), with their content."""
    found: list[AssessmentItem] = []
    items = TableItems(location, element_id, found.append)
    for cell in sorted(cells, key=lambda cell: (cell.row, cell.col)):
        items.add(*cell)
    items.close()
    return found


# --- judgment units (module doc) ----------------------------------------------------------------------------------

_COLUMN, _ROW, _ABOVE = "[column header] ", "[row header] ", "[from above] "


def _cell_lines(cell: TableCell, role: str = "") -> list[str]:
    """One cell as the model reads it, the same for a value and a header (`role`): its shown text and, apart, the
    value stored with it — whatever a query can serve of the cell is judged (#61 review N03)."""
    lines = [f"{role}{cell.row},{cell.col}: {cell.text}"]
    if cell.raw is not None:
        lines.append(f"{role}{cell.row},{cell.col} value: {cell.raw}")
    return lines


def _table_units(content: Mapping[str, Any]) -> list[str]:
    """One unit per row of a table block: the row's column headers and the cells reaching into it, then its cells
    (a header row's as column headers, a row of values with its header cells as row headers)."""
    cells = [TableCell(*cell) for cell in content.get("cells") or ()]
    context = content.get("context") or {}
    structure = _Structure([TableCell(*cell) for cell in context.get("band") or ()], bool(context.get("band_open")),
                           [TableCell(*cell) for cell in context.get("reaching") or ()])
    units = []
    for row, group in groupby(cells, key=lambda cell: cell.row):
        own = list(group)
        headers, reaching = structure.context(row, own)
        header_row = structure.header_row(row, own)
        lines = [line for cell in headers for line in _cell_lines(cell, _COLUMN)]
        lines += [line for cell in reaching for line in _cell_lines(cell, _ROW if cell.header else _ABOVE)]
        for cell in own:
            lines += _cell_lines(cell, _COLUMN if header_row else _ROW if cell.header else "")
        units.append("\n".join(lines))
        structure.advance(row, own)
    return units


def judgment_units(content: Mapping[str, Any] | None) -> list[str]:
    """The judgment units of an item's content, each as the model reads it (module doc): a table block's rows with
    what each is read with, else the whole content."""
    if not content:
        return [""]
    if "cells" in content:
        return _table_units(content) or [""]
    return ["\n".join(str(content[key]) for key in ("markup", "text") if content.get(key))]


def without_content(item: AssessmentItem) -> AssessmentItem:
    return AssessmentItem(item.source_range, item.evidence_kind, item.content_hash, None, item.subject)


def table_check_items(items: Sequence[AssessmentItem]) -> list[TableCheckItem]:
    """What a dataset table records of its items (`TableExtension.check_items`)."""
    return [TableCheckItem(source_location=item.source_range.source_locations[0], evidence_kind=item.evidence_kind,
                           content_hash=item.content_hash, subject=item.subject) for item in items]


def caption_item(location: SourceLocation, caption: str, element_id: ElementId) -> AssessmentItem:
    """The item of a dataset table's caption (shown with its summary, its cards and query results): it may come
    from outside the table's cells (an XLSX title cell, a caption element), so it is checked as text of its own."""
    return make_item(location_range(location), EvidenceKind.BODY_TEXT,
                     assessment_value(EvidenceKind.BODY_TEXT, text=caption), subject=element_subject(element_id))


def element_cells(extension: TableExtension) -> list[TableCell]:
    """An element's cells as a table grid reads them (`tables.sources.grid_from_element`): the shown text is the
    cell's raw text, or its value when it has none; an element stores no other value; its header cells are the
    ones its markup marks (`is_header`)."""
    cells = []
    for cell in extension.cells:
        value = cell.value
        text = value.raw if value.raw is not None else ("" if value.value is None else str(value.value))
        cells.append(TableCell(cell.row, cell.col, cell.row_span, cell.col_span, text, None, bool(cell.is_header)))
    return cells


def needs_reprocess(element: Element) -> bool:
    """A dataset table element whose check items cannot be checked (#61 review R10): none were recorded (published
    before them; a dataset table records at least its blocks, so none at all is never "nothing to check"), or they
    name no subject (recorded before the subjects, table extension < 1.2.0)."""
    data = element.extension.data if element.extension is not None and element.element_type == ElementType.TABLE \
        else {}
    if data.get("representation") != "dataset":
        return False
    items = data.get("check_items") or []
    return not items or any(not isinstance(item, dict) or not item.get("subject") for item in items)


def element_check_items(element: Element) -> list[AssessmentItem]:
    """The check items of a whole element (module doc)."""
    location = element.source_locations[0]
    if needs_reprocess(element):
        return [AssessmentItem(location_range(location), EvidenceKind.TABLE_VALUE, UNASSESSED_TABLE,
                               subject=element_subject(element.element_id))]
    if element.element_type == ElementType.TABLE and element.extension is not None:
        extension = TableExtension.model_validate(element.extension.data)
        if extension.representation == "dataset":
            return [AssessmentItem(location_range(item.source_location), item.evidence_kind, item.content_hash,
                                   subject=item.subject) for item in extension.check_items or ()]
        if extension.cells:
            return table_block_items(location, element.element_id, element_cells(extension))
    if not element.text:
        return []
    return [make_item(location_range(location), EvidenceKind.BODY_TEXT,
                      assessment_value(EvidenceKind.BODY_TEXT, text=element.text),
                      subject=element_subject(element.element_id))]


def generated_text_item(anchor: Element, text: str, representation_kind: str, section_element_id: ElementId | None,
                        element_ids: Sequence[ElementId]) -> AssessmentItem:
    """The item of a text generated from the document (a section summary, the document overview: contract 5.1):
    its range is the source units of the element it is anchored at; its target is the generated representation
    as the representation identifies it — its kind, the section it summarizes (none: the whole document) and the
    elements it was made from (`element_ids`) — never that element (#61 review R02-1, R02-2). Assessed when its
    publication is made (`publish`)."""
    units = sorted({location.source_unit_id for location in anchor.source_locations})
    return make_item(SourceRange(document_id=anchor.document_id, source_unit_ids=units), EvidenceKind.BODY_TEXT,
                     assessment_value(EvidenceKind.BODY_TEXT, text=text),
                     subject=AssessmentSubject(kind="generated", representation_kind=str(representation_kind),
                                               element_id=section_element_id, element_ids=list(element_ids)))


def content_unit_item(heading: str, text: str, elements: Sequence[Element], section_id: ElementId | None
                      ) -> AssessmentItem:
    """The item of one content unit of the `document`-mode assessment (contract 3.13 #51): the unit's text after its
    heading path, judged whole; its range is the source units and first locations of its elements; its target is
    the unit (its section, the elements it holds)."""
    locations = list({(location.source_unit_id, location.model_dump_json()): location
                      for element in elements for location in element.source_locations[:1]}.values())
    units = sorted({location.source_unit_id for location in locations})
    value = assessment_value(EvidenceKind.BODY_TEXT, text=f"{heading}\n{text}" if heading else text)
    return make_item(SourceRange(document_id=elements[0].document_id, source_unit_ids=units,
                                 source_locations=locations), EvidenceKind.BODY_TEXT, value,
                     subject=AssessmentSubject(kind="content_unit", element_id=section_id,
                                               element_ids=[element.element_id for element in elements]))


def unit_label_item(unit: SourceUnit) -> AssessmentItem | None:
    """The item of a unit's label when it is not just its number (structural identifiers are not content)."""
    if not unit.label or unit.label == str(unit.ordinal):
        return None
    return make_item(SourceRange(document_id=unit.document_id, source_unit_ids=[unit.source_unit_id]),
                     EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text=unit.label),
                     subject=AssessmentSubject(kind="unit_label"))
