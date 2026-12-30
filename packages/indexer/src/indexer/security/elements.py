"""The items of the document assessment (contract 3.13 #51) and the text a model reads a table as.

- the items (`AssessmentItem`): one per content unit of the generation (`content_unit_item`: the unit's text after
  its heading path) and one per source unit label that is content (`unit_label_item`);
- `table_rows`: the text of a table's leading cells (`ingestion.table_preview`: the document overview and the
  document assessment read a table the same way): one line group per row, each row with the
  column headers and the merged cells that apply to it, as the table's structure marks headers (`element_cells`,
  the cells layer's header flag; never guessed here).

The range of an item is where its content lies (the element's first location; `source_range_key` leaves out fields
without a value); which target it is, is its subject (`contract.values.AssessmentSubject`): contents that share a
location — the paragraphs of a DOCX file, whose locations are the whole file — are separate targets.
"""
from collections.abc import Iterable, Sequence
from itertools import groupby
from typing import NamedTuple

from indexer.contract.common import ElementId
from indexer.contract.model import Element, TableExtension
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import AssessmentSubject, SourceRange
from indexer.security.items import AssessmentItem, assessment_value, make_item


class TableCell(NamedTuple):
    """One cell of a table as its dataset's cells layer (or its element) holds it."""
    row: int
    col: int
    row_span: int
    col_span: int
    text: str
    raw: str | None  # the stored value, when it differs from the text
    header: bool  # a header cell as the table's structure marks it


def _columns(cells: Iterable[TableCell]) -> set[int]:
    """The columns the cells occupy (their column spans)."""
    return {col for cell in cells for col in range(cell.col, cell.col + max(1, cell.col_span))}


def _last_row(cell: TableCell) -> int:
    return cell.row + max(1, cell.row_span) - 1


class _Structure:
    """What the rows of a table are read with, as they come in order (module doc): the band of column headers in
    force (and whether the last row read was a header row, so a next one extends it), and the cells of earlier
    rows that reach into the rows to come (a row header, a merged value)."""

    def __init__(self):
        self.band: list[TableCell] = []
        self.band_open = False
        self.reaching: list[TableCell] = []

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


_COLUMN, _ROW, _ABOVE = "[column header] ", "[row header] ", "[from above] "


def _cell_lines(cell: TableCell, role: str = "") -> list[str]:
    """One cell as the model reads it, the same for a value and a header (`role`): its shown text and, apart, the
    value stored with it — whatever a query can serve of the cell is judged (#61 review N03)."""
    lines = [f"{role}{cell.row},{cell.col}: {cell.text}"]
    if cell.raw is not None:
        lines.append(f"{role}{cell.row},{cell.col} value: {cell.raw}")
    return lines


def table_rows(cells: Iterable[TableCell]) -> list[str]:
    """One text per row of a table's cells, in row order: the row's column headers and the cells reaching into it,
    then its cells (a header row's as column headers, a row of values with its header cells as row headers)."""
    structure = _Structure()
    rows = []
    for row, group in groupby(cells, key=lambda cell: cell.row):
        own = list(group)
        headers, reaching = structure.context(row, own)
        header_row = structure.header_row(row, own)
        lines = [line for cell in headers for line in _cell_lines(cell, _COLUMN)]
        lines += [line for cell in reaching for line in _cell_lines(cell, _ROW if cell.header else _ABOVE)]
        for cell in own:
            lines += _cell_lines(cell, _COLUMN if header_row else _ROW if cell.header else "")
        rows.append("\n".join(lines))
        structure.advance(row, own)
    return rows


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


def judgment_units(text: str, blocks: Iterable[tuple[str, Sequence[str]]]) -> list[str]:
    """The judgment units (paragraphs, table rows) of a content unit's `text`. `blocks`: in order, each element's
    text as it lies in `text` (on lines of its own) and the units that text is made of. What lies between the
    blocks (sub-headings) is one unit per line, so nothing of `text` is left out."""
    lined, parts, start = f"\n{text}\n", [], 0
    for block, units in blocks:
        at = lined.index(f"\n{block}\n", start)
        parts += [*lined[start:at].split("\n"), *units]
        start = at + len(block) + 1
    return [part for part in [*parts, *lined[start:].split("\n")] if part.strip()]


def content_unit_item(heading: str, text: str, elements: Sequence[Element], section_id: ElementId | None,
                      parts: Sequence[str]) -> AssessmentItem:
    """The item of one content unit of the `document`-mode assessment (contract 3.13 #51): the unit's text after its
    heading path, judged whole; its range is the source units and first locations of its elements; its target is
    the unit (its section, the elements it holds). `parts`: the judgment units of `text` (the heading path is one
    more)."""
    locations = list({(location.source_unit_id, location.model_dump_json()): location
                      for element in elements for location in element.source_locations[:1]}.values())
    units = sorted({location.source_unit_id for location in locations})
    value = assessment_value(EvidenceKind.BODY_TEXT, f"{heading}\n{text}" if heading else text)
    return make_item(SourceRange(document_id=elements[0].document_id, source_unit_ids=units,
                                 source_locations=locations), EvidenceKind.BODY_TEXT, value,
                     subject=AssessmentSubject(kind="content_unit", element_id=section_id,
                                               element_ids=[element.element_id for element in elements]),
                     parts=[heading, *parts] if heading else parts)


def unit_label_item(unit: SourceUnit) -> AssessmentItem | None:
    """The item of a unit's label when it is not just its number (structural identifiers are not content)."""
    if not unit.label or unit.label == str(unit.ordinal):
        return None
    return make_item(SourceRange(document_id=unit.document_id, source_unit_ids=[unit.source_unit_id]),
                     EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, unit.label),
                     subject=AssessmentSubject(kind="unit_label"))
