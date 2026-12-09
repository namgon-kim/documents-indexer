"""The check items of the document model: what an assessment covers and what a provision check asks (contract
3.13 판별 여부와 재사용, 4.9 공통 제공 전 판별; #61).

Every path builds its items here, so the same content at the same place is the same item: the upload assessment
(over a model built from the locally read content), the extraction assessment (over the generation it publishes)
and every provision check (search hits, read views, relations, query results, table cards, citations, the
document API). What is provided is an element of the document model, so an item is made from an element:

- an element other than a table: one `body_text` item of its text (none when the text is empty);
- a table: `table_value` items of its cells in blocks of `TABLE_BLOCK_ROWS` rows (`table_block_items`). A block
  is one target: the table's element and its rows (`AssessmentSubject.element_range`), so the blocks of one table
  never replace each other and a block's identity does not depend on its content (#61 review R02). A cell gives
  its shown text and, when it differs, the value stored with it (`TableCell`). A block is read in its context:
  the header cells of the table outside it, as the table's structure marks them (never guessed here), so a value
  of a later block is judged with the column it belongs to (#61 review R09-1). A table has one reading as targets:
  the cells its dataset stores when it gets one (the upload assessment reads the same grids), else its element's
  cells (#61 review R02-1);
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
from collections.abc import Callable, Iterable, Sequence

from indexer.contract.common import ElementId
from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableCheckItem, TableExtension
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import AssessmentSubject, ElementRange, RowRange, SourceLocation, SourceRange
from indexer.security.items import AssessmentItem, assessment_value, make_item

# Rows of one table block: a block is one assessment target whatever its content (its rows are its identity).
# The size of a model call is not decided here: the assessment batches items and splits one larger than the
# model's input (`security.service`, `security.gateway_assessor`).
TABLE_BLOCK_ROWS = 50

# (grid row, column, shown text, stored value or None, a header cell as the table's structure marks it)
TableCell = tuple[int, int, str, str | None, bool]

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


def _block_item(location: SourceLocation, block: int, cells: Sequence[TableCell], element_id: ElementId,
                headers: Sequence[tuple[int, int, str]]) -> AssessmentItem:
    values: list[tuple[str, str]] = []
    for row, col, text, raw, _ in sorted(cells, key=lambda cell: (cell[0], cell[1])):
        values.append((f"{row},{col}", text or ""))
        if raw is not None and raw != (text or ""):
            values.append((f"{row},{col} value", raw))  # the stored value a query serves, judged with the text
    context = [(f"{row},{col}", text) for row, col, text in headers]  # the header cells before the block
    return make_item(location_range(location), EvidenceKind.TABLE_VALUE,
                     assessment_value(EvidenceKind.TABLE_VALUE, cells=values, context=context),
                     subject=element_subject(element_id, block_range(block)))


class TableItems:
    """A table's check items made from its cells as they come, in row order (module doc): each block's item, with
    its content, goes to `emit` as soon as the cells move past the block, so a streamed table is never held whole
    (#61 review R09). `close` gives the items without their content, as the element records them."""

    def __init__(self, location: SourceLocation, element_id: ElementId,
                 emit: Callable[[AssessmentItem], None] = lambda item: None):
        self._location, self._emit, self._element_id = location, emit, element_id
        self._block: int | None = None
        self._cells: list[TableCell] = []
        self._items: list[AssessmentItem] = []
        self._headers: list[tuple[int, int, str]] = []  # header cells of the blocks already emitted

    def add(self, row: int, col: int, text: str | None, raw: str | None, header: bool = False) -> None:
        block = row // TABLE_BLOCK_ROWS
        if self._block is not None and block < self._block:
            raise ValueError("table cells must come in row order")
        if self._block is not None and block != self._block:
            self._flush()
        self._block = block
        self._cells.append((row, col, text or "", raw, bool(header)))

    def _flush(self) -> None:
        if self._block is not None and self._cells:
            item = _block_item(self._location, self._block, self._cells, self._element_id, self._headers)
            self._emit(item)
            self._items.append(without_content(item))
            self._headers += [(row, col, text) for row, col, text, _, header
                              in sorted(self._cells, key=lambda cell: (cell[0], cell[1])) if header]
        self._cells = []

    def close(self, caption: str | None = None) -> list[AssessmentItem]:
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
    for cell in sorted(cells, key=lambda cell: (cell[0], cell[1])):
        items.add(*cell)
    items.close()
    return found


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
        cells.append((cell.row, cell.col, text, None, bool(cell.is_header)))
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


def unit_label_item(unit: SourceUnit) -> AssessmentItem | None:
    """The item of a unit's label when it is not just its number (structural identifiers are not content)."""
    if not unit.label or unit.label == str(unit.ordinal):
        return None
    return make_item(SourceRange(document_id=unit.document_id, source_unit_ids=[unit.source_unit_id]),
                     EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text=unit.label),
                     subject=AssessmentSubject(kind="unit_label"))
