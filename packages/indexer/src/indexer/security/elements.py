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
  its shown text and, when it differs, the value stored with it (`TableCell`). A value is judged with the headers
  that apply to it, as the table's structure marks them (the cells layer's header flag, an element cell's
  `is_header`; never guessed here): a row of header cells only is a column header row, consecutive ones a band,
  and a cell's column headers are those of the nearest band above it covering its column; a header cell in a row
  with values is that row's header. A block keeps, as its context, the band in force where it starts (only for
  the columns it holds); the model input of a block is made by `table_parts`, which gives every part the headers
  of its own rows and columns, whatever the split (#61 review R09-1, R09-2, R09-3). A table has one reading as targets:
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
from collections.abc import Callable, Iterable, Mapping, Sequence
from itertools import groupby
from typing import Any, NamedTuple

from indexer.contract.common import ElementId
from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableCheckItem, TableExtension
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import AssessmentSubject, ElementRange, RowRange, SourceLocation, SourceRange
from indexer.embedding_input import split_text_ranges
from indexer.security.items import AssessmentItem, assessment_value, make_item

# Rows of one table block: a block is one assessment target whatever its content (its rows are its identity).
# The size of a model call is not decided here: the assessment batches items and splits one larger than the
# model's input (`security.service`, `security.gateway_assessor`).
TABLE_BLOCK_ROWS = 50
# The least room a part of a cut value must have next to its headers; below it the value is not assessed with its
# context (`InputTooSmall`).
MIN_VALUE_BYTES = 32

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


def _covers(cell: TableCell, col: int) -> bool:
    return cell.col <= col < cell.col + max(1, cell.col_span)


def _block_item(location: SourceLocation, block: int, cells: Sequence[TableCell], element_id: ElementId,
                band: Sequence[TableCell]) -> AssessmentItem:
    """A block's item: its cells (the data) and, apart, the band of column headers in force where it starts for
    the columns it holds (the context), both in its hashed value."""
    ordered = sorted(cells, key=lambda cell: (cell.row, cell.col))
    columns = {col for cell in ordered for col in range(cell.col, cell.col + max(1, cell.col_span))}
    context = [cell for cell in band if any(_covers(cell, col) for col in columns)]
    return make_item(location_range(location), EvidenceKind.TABLE_VALUE,
                     assessment_value(EvidenceKind.TABLE_VALUE, table_cells=ordered, table_context=context),
                     subject=element_subject(element_id, block_range(block)))


class TableItems:
    """A table's check items made from its cells as they come, in row order (module doc): each block's item, with
    its content, goes to `emit` as soon as the cells move past the block, so a streamed table is never held whole
    (#61 review R09). Only the band of column headers in force is kept between blocks, never every header seen
    (#61 review R09-3). `close` gives the items without their content, as the element records them."""

    def __init__(self, location: SourceLocation, element_id: ElementId,
                 emit: Callable[[AssessmentItem], None] = lambda item: None):
        self._location, self._emit, self._element_id = location, emit, element_id
        self._block: int | None = None
        self._cells: list[TableCell] = []
        self._items: list[AssessmentItem] = []
        self._row: list[TableCell] = []  # the row being read
        self._band: list[TableCell] = []  # the column header band in force after the rows read
        self._band_open = False  # the last row read was a header row: a next one extends the band
        self._start_band: list[TableCell] = []  # the band in force where the current block starts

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
            self._block, self._start_band = block, list(self._band)
        cell = TableCell(row, col, max(1, row_span or 1), max(1, col_span or 1), text or "",
                         None if raw is None or raw == (text or "") else str(raw), bool(header))
        self._row.append(cell)
        self._cells.append(cell)

    def _finish_row(self) -> None:
        if self._row and all(cell.header for cell in self._row):  # a column header row
            self._band = [*self._band, *self._row] if self._band_open else list(self._row)
            self._band_open = True
        elif self._row:
            self._band_open = False
        self._row = []

    def _flush(self) -> None:
        if self._block is not None and self._cells:
            item = _block_item(self._location, self._block, self._cells, self._element_id, self._start_band)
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


# --- the model input of a table block (#61 review R09-2, R09-3) ---------------------------------------------------

class _Row(NamedTuple):
    cells: list[TableCell]  # the row's cells (values, and its row headers)
    columns: list[TableCell]  # the column headers in force for its values (header rows: none)


def _rows(content: Mapping[str, Any]) -> list[_Row]:
    """The block's rows, each with the column headers in force for it: the band of the block's context, replaced
    (or extended) by header rows inside the block, as `TableItems` reads them."""
    cells = [TableCell(*cell) for cell in content.get("cells") or ()]
    band = [TableCell(*cell) for cell in content.get("context") or ()]
    band_open = bool(band) and bool(cells) and max(cell.row + cell.row_span - 1 for cell in band) == cells[0].row - 1
    rows: list[_Row] = []
    for _, group in groupby(cells, key=lambda cell: cell.row):
        row = list(group)
        if all(cell.header for cell in row):
            band = [*band, *row] if band_open else list(row)
            band_open = True
            rows.append(_Row(row, []))
            continue
        band_open = False
        columns = [header for header in band if any(_covers(header, cell.col) for cell in row if not cell.header)]
        rows.append(_Row(row, columns))
    return rows


class InputTooSmall(ValueError):
    """The context a value must be read with does not fit the model input by itself: no part of it can be judged
    as what it is, so the item is not assessed (`table_parts`; #61 review R09-4)."""


def _byte_size(text: str) -> int:
    return len(text.encode("utf-8"))


def split_text(text: str, budget: int) -> list[str]:
    """`text` in consecutive parts of at most `budget` bytes, nothing cut off: lines whole while they fit, a longer
    line at word boundaries, a word longer than that at the byte bound (`embedding_input.split_text_ranges`)."""
    parts, current = [], ""
    for line in text.split("\n"):
        pieces = [line] if _byte_size(line) <= budget else [
            piece for piece, _, _ in split_text_ranges(line, max_bytes=budget)]
        for piece in pieces:
            joined = f"{current}\n{piece}" if current else piece
            if current and _byte_size(joined) > budget:
                parts.append(current)
                joined = piece
            current = joined
    if current:
        parts.append(current)
    return parts


def _cell_lines(cell: TableCell, role: str = "") -> list[tuple[str, str]]:
    """(label, value) of one cell as the model reads it, the same for a value and a header (`role`): its shown text
    and, apart, the value stored with it — whatever a query can serve of the cell is judged (#61 review N03)."""
    lines = [(f"{role}{cell.row},{cell.col}", cell.text)]
    if cell.raw is not None:
        lines.append((f"{role}{cell.row},{cell.col} value", cell.raw))
    return lines


_COLUMN, _ROW = "[column header] ", "[row header] "


def _labelled(rows: Sequence[_Row], columns: Iterable[int] | None = None
              ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(context, data) lines of `rows` (only `columns` of them, when given): the column headers in force for them;
    then each row, a header row as column headers, a row of values with its row headers before its values."""
    wanted = set(columns) if columns is not None else None

    def kept(cell: TableCell) -> bool:
        return wanted is None or any(_covers(cell, col) for col in wanted)

    headers = {}
    for row in rows:
        for header in row.columns:
            if kept(header):
                headers[(header.row, header.col)] = header
    context = [line for _, cell in sorted(headers.items()) for line in _cell_lines(cell, _COLUMN)]
    data: list[tuple[str, str]] = []
    for row in rows:
        header_row = all(cell.header for cell in row.cells)
        for cell in row.cells:
            if header_row:
                data += _cell_lines(cell, _COLUMN)
            elif cell.header:
                data += _cell_lines(cell, _ROW)
            elif kept(cell):
                data += _cell_lines(cell)
    return context, data


def _text(lines: Iterable[tuple[str, str]]) -> str:
    return "\n".join(f"{label}: {value}" for label, value in lines)


def _whole(rows: Sequence[_Row], columns: Iterable[int] | None = None) -> str:
    context, data = _labelled(rows, columns)
    return _text([*context, *data])


def table_parts(content: Mapping[str, Any], budget: int | None = None) -> list[str]:
    """The model input of a table block, in parts of at most `budget` bytes each (all of it as one part without a
    bound), every part with the headers its values are read with (#61 review R09-2, R09-3, R09-4): whole rows while
    they fit, each part with the column headers of its rows and columns and every row with its row headers; a row
    too large is cut into groups of its columns, each with the headers of those columns; a single cell too large
    is cut as text, each part of it with the cell's headers. `InputTooSmall` when those headers alone do not fit."""
    rows = _rows(content)
    if budget is None:
        return [_whole(rows)]

    def fits(text: str) -> bool:
        return _byte_size(text) <= budget

    parts: list[str] = []
    current: list[_Row] = []
    for row in rows:
        if fits(_whole([*current, row])):
            current.append(row)
            continue
        if current:
            parts.append(_whole(current))
            current = []
        if fits(_whole([row])):
            current = [row]
            continue
        parts += _column_parts(row, budget)
    if current:
        parts.append(_whole(current))
    return parts


def _column_parts(row: _Row, budget: int) -> list[str]:
    columns = sorted({cell.col for cell in row.cells if not cell.header})
    if not columns:  # a header row beyond the model input: its cells are values that need no context
        return _split_lines([], _labelled([row])[1], budget)
    parts: list[str] = []
    group: list[int] = []
    for col in columns:
        if _byte_size(_whole([row], [*group, col])) <= budget:
            group.append(col)
            continue
        if group:
            parts.append(_whole([row], group))
        group = [col]
        if _byte_size(_whole([row], group)) > budget:  # one cell beyond the model input
            context, data = _labelled([row], group)
            row_headers = [line for line in data if line[0].startswith(_ROW)]
            values = [line for line in data if not line[0].startswith(_ROW)]
            parts += _split_lines([*context, *row_headers], values, budget)
            group = []
    if group:
        parts.append(_whole([row], group))
    return parts


def _split_lines(context: list[tuple[str, str]], values: list[tuple[str, str]], budget: int) -> list[str]:
    """`values` in parts of at most `budget` bytes, each with all of `context`: whole lines while they fit, a value
    too long cut as text (`split_text`), every cut part labelled with its cell and its place."""
    head = _text(context)
    base = _byte_size(head) + (1 if head else 0)

    def part(lines: list[str]) -> str:
        return "\n".join([*([head] if head else []), *lines])

    parts: list[str] = []
    current: list[str] = []
    for label, value in values:
        line = f"{label}: {value}"
        if _byte_size(part([*current, line])) <= budget:
            current.append(line)
            continue
        if current:
            parts.append(part(current))
            current = []
        if _byte_size(part([line])) <= budget:
            current = [line]
            continue
        room = budget - base - _byte_size(label) - 16  # the label and its "(k/n): "
        if room < MIN_VALUE_BYTES:
            raise InputTooSmall("the headers a value is read with do not fit the model input")
        pieces = split_text(value, room)
        parts += [part([f"{label} ({index}/{len(pieces)}): {piece}"]) for index, piece in enumerate(pieces, 1)]
    if current:
        parts.append(part(current))
    return parts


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


def unit_label_item(unit: SourceUnit) -> AssessmentItem | None:
    """The item of a unit's label when it is not just its number (structural identifiers are not content)."""
    if not unit.label or unit.label == str(unit.ordinal):
        return None
    return make_item(SourceRange(document_id=unit.document_id, source_unit_ids=[unit.source_unit_id]),
                     EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text=unit.label),
                     subject=AssessmentSubject(kind="unit_label"))
