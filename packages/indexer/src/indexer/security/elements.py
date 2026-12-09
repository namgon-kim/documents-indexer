"""The check items of the document model: what an assessment covers and what a provision check asks (contract
3.13 판별 여부와 재사용, 4.9 공통 제공 전 판별; #61).

Every path builds its items here, so the same content at the same place is the same item: the upload assessment
(over a model built from the locally read content), the extraction assessment (over the generation it publishes)
and every provision check (search hits, read views, relations, query results, table cards, citations, the
document API). What is provided is an element of the document model, so an item is made from an element:

- an element other than a table: one `body_text` item of its text (none when the text is empty);
- a table: `table_value` items of its cells in blocks of `TABLE_BLOCK_ROWS` rows (`table_block_items`). A block
  is one target: the table's location and its rows (`element_range`), so the blocks of one table never replace
  each other and a block's identity does not depend on its content (#61 review R02). A cell gives its shown text
  and, when it differs, the value stored with it (`TableCell`);
- a dataset table: its items are made from the cells its dataset stores — the cells layer the builder writes,
  each cell's shown text and stored value, the values its SQL views serve (#61 review R03) — while the builder
  writes them (`TableItems`, one block at a time, #61 review R09), and recorded with the element
  (`TableExtension.check_items`, hashes only), since the element keeps only some of its cells. They cover every
  row and every part of a table merged across pages; whatever is derived from the table (a query result, a
  card's values, a range of cells, its summary text) depends on that content and is checked by these items, never
  by an item of its own. A dataset table element without them was published before they existed: its items are
  one item that is never assessed (`needs_reprocess`), so it is not provided until the document is reprocessed
  (#61 review R10).

The range of an item is the element's first location (`source_range_key` leaves out fields without a value), and
the item names its element (`element_id`): elements that share a location — the paragraphs of a DOCX file, whose
locations are the whole file — are separate targets (#61 review R02).
A source unit's label (an XLSX sheet name, an HWP/HWPX section label) is content too (`unit_label_item`).
"""
from collections.abc import Callable, Iterable, Sequence

from indexer.contract.common import ElementId
from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableCheckItem, TableExtension
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import ElementRange, RowRange, SourceLocation, SourceRange
from indexer.security.items import AssessmentItem, assessment_value, make_item

# Rows of one table block: a block is one assessment target whatever its content (its rows are its identity).
# The size of a model call is not decided here: the assessment batches items and splits one larger than the
# model's input (`security.service`, `security.gateway_assessor`).
TABLE_BLOCK_ROWS = 50

TableCell = tuple[int, int, str, str | None]  # (grid row, column, shown text, stored value or None)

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


def _block_item(location: SourceLocation, block: int, cells: Sequence[TableCell],
                element_id: ElementId | None) -> AssessmentItem:
    values: list[tuple[str, str]] = []
    for row, col, text, raw in sorted(cells, key=lambda cell: (cell[0], cell[1])):
        values.append((f"{row},{col}", text or ""))
        if raw is not None and raw != (text or ""):
            values.append((f"{row},{col} value", raw))  # the stored value a query serves, judged with the text
    return make_item(location_range(location), EvidenceKind.TABLE_VALUE,
                     assessment_value(EvidenceKind.TABLE_VALUE, cells=values), element_range=block_range(block),
                     element_id=element_id)


class TableItems:
    """A table's check items made from its cells as they come, in row order (module doc): each block's item, with
    its content, goes to `emit` as soon as the cells move past the block, so a streamed table is never held whole
    (#61 review R09). `close` gives the items without their content, as the element records them."""

    def __init__(self, location: SourceLocation, emit: Callable[[AssessmentItem], None] = lambda item: None, *,
                 element_id: ElementId | None = None):
        self._location, self._emit, self._element_id = location, emit, element_id
        self._block: int | None = None
        self._cells: list[TableCell] = []
        self._items: list[AssessmentItem] = []

    def add(self, row: int, col: int, text: str | None, raw: str | None) -> None:
        block = row // TABLE_BLOCK_ROWS
        if self._block is not None and block < self._block:
            raise ValueError("table cells must come in row order")
        if self._block is not None and block != self._block:
            self._flush()
        self._block = block
        self._cells.append((row, col, text or "", raw))

    def _flush(self) -> None:
        if self._block is not None and self._cells:
            item = _block_item(self._location, self._block, self._cells, self._element_id)
            self._emit(item)
            self._items.append(without_content(item))
        self._cells = []

    def close(self, caption: str | None = None) -> list[AssessmentItem]:
        self._flush()
        self._block = None
        if caption:
            item = caption_item(self._location, caption, self._element_id)
            self._emit(item)
            self._items.append(without_content(item))
        return list(self._items)


def table_block_items(location: SourceLocation, cells: Iterable[TableCell], element_id: ElementId | None = None
                      ) -> list[AssessmentItem]:
    """The items of a table held whole (an element's cells, a grid), with their content."""
    found: list[AssessmentItem] = []
    items = TableItems(location, found.append, element_id=element_id)
    for cell in sorted(cells, key=lambda cell: (cell[0], cell[1])):
        items.add(*cell)
    items.close()
    return found


def without_content(item: AssessmentItem) -> AssessmentItem:
    return AssessmentItem(item.source_range, item.evidence_kind, item.content_hash, None, item.element_range,
                          item.element_id)


def table_check_items(items: Sequence[AssessmentItem]) -> list[TableCheckItem]:
    """What a dataset table records of its items (`TableExtension.check_items`)."""
    return [TableCheckItem(source_location=item.source_range.source_locations[0], evidence_kind=item.evidence_kind,
                           content_hash=item.content_hash, element_id=item.element_id,
                           element_range=item.element_range) for item in items]


def caption_item(location: SourceLocation, caption: str, element_id: ElementId | None = None) -> AssessmentItem:
    """The item of a dataset table's caption (shown with its summary, its cards and query results): it may come
    from outside the table's cells (an XLSX title cell, a caption element), so it is checked as text of its own."""
    return make_item(location_range(location), EvidenceKind.BODY_TEXT,
                     assessment_value(EvidenceKind.BODY_TEXT, text=caption), element_id=element_id)


def element_cells(extension: TableExtension) -> list[TableCell]:
    """An element's cells as a table grid reads them (`tables.sources.grid_from_element`): the shown text is the
    cell's raw text, or its value when it has none; an element stores no other value."""
    cells = []
    for cell in extension.cells:
        value = cell.value
        text = value.raw if value.raw is not None else ("" if value.value is None else str(value.value))
        cells.append((cell.row, cell.col, text, None))
    return cells


def needs_reprocess(element: Element) -> bool:
    """A dataset table element published before its check items were recorded (#61 review R10)."""
    data = element.extension.data if element.extension is not None and element.element_type == ElementType.TABLE \
        else {}
    return data.get("representation") == "dataset" and data.get("check_items") is None


def element_check_items(element: Element) -> list[AssessmentItem]:
    """The check items of a whole element (module doc)."""
    location = element.source_locations[0]
    if needs_reprocess(element):
        return [AssessmentItem(location_range(location), EvidenceKind.TABLE_VALUE, UNASSESSED_TABLE,
                               element_id=element.element_id)]
    if element.element_type == ElementType.TABLE and element.extension is not None:
        extension = TableExtension.model_validate(element.extension.data)
        if extension.representation == "dataset":
            return [AssessmentItem(location_range(item.source_location), item.evidence_kind, item.content_hash,
                                   element_range=item.element_range, element_id=item.element_id)
                    for item in extension.check_items or ()]
        if extension.cells:
            return table_block_items(location, element_cells(extension), element.element_id)
    if not element.text:
        return []
    return [make_item(location_range(location), EvidenceKind.BODY_TEXT,
                      assessment_value(EvidenceKind.BODY_TEXT, text=element.text), element_id=element.element_id)]


def generated_text_item(anchor: Element, text: str) -> AssessmentItem:
    """The item of a text generated from the document (a section summary, the document overview: contract 5.1),
    by the source units of the element it is anchored at and that element (two sections on one page are two
    targets). Assessed when its publication is made (`publish`)."""
    units = sorted({location.source_unit_id for location in anchor.source_locations})
    return make_item(SourceRange(document_id=anchor.document_id, source_unit_ids=units), EvidenceKind.BODY_TEXT,
                     assessment_value(EvidenceKind.BODY_TEXT, text=text), element_id=anchor.element_id)


def unit_label_item(unit: SourceUnit) -> AssessmentItem | None:
    """The item of a unit's label when it is not just its number (structural identifiers are not content)."""
    if not unit.label or unit.label == str(unit.ordinal):
        return None
    return make_item(SourceRange(document_id=unit.document_id, source_unit_ids=[unit.source_unit_id]),
                     EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text=unit.label))
