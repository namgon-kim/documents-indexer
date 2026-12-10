"""The checked content of the element a hit points at: what evidence is judged against (`location`).

One basis for every kind of evidence: the element's content that the executor's pre-provision check covers
(`search.service.rerank_text` — the cell grid of a grid table, otherwise the element text — and, for a dataset
table, the cells of its cells layer, which the table's check items cover whole). A hit's excerpt is a view of it, cut
to where the search matched, and decides nothing; a cell is never read from anywhere else.

- `lines`: the lines of the element's checked text (a grid table: one line per row);
- `cell_readings`: the cells starting at a position (table coordinates from 0), each read as the table reads it —
  with the column headers above it and the row headers to its left, since a case's `contains_line` may name the
  row (`설비비`), the column (`2026년`) and the value (`15.25`) of one cell;
- `units`: the source units (pages, slides) the table lies on at a row: the table's fragments name the unit and
  the rows each holds, so a cell is on the pages of its own fragment only.
"""
from collections.abc import Mapping
from typing import Any

from indexer.contract.enums import ElementType
from indexer.contract.model import Cell, Element, TableExtension
from indexer.contract.values import ElementRef
from indexer.datasets.access import DatasetAccess
from indexer.search.service import rerank_text
from indexer.store.model.interface import ModelStore


def _above(header: Cell, row: int, col: int) -> bool:
    return header.row + header.row_span - 1 < row and header.col <= col < header.col + header.col_span


def _left(header: Cell, row: int, col: int) -> bool:
    return header.col + header.col_span - 1 < col and header.row <= row < header.row + header.row_span


class ElementContent:
    def __init__(self, models: ModelStore, datasets: DatasetAccess):
        self.models, self.datasets = models, datasets
        self._elements: dict[tuple[str, int, str], Element | None] = {}

    def _element(self, ref: Mapping[str, Any]) -> Element | None:
        key = (ref["document_id"], ref["generation"], ref["element_id"])
        if key not in self._elements:
            self._elements[key] = self.models.get_element(*key)
        return self._elements[key]

    def _table(self, hit: Mapping[str, Any]) -> tuple[Element, TableExtension] | None:
        element = self._element(hit["element_ref"])
        if element is None or element.element_type != ElementType.TABLE or element.extension is None:
            return None
        return element, TableExtension.model_validate(element.extension.data)

    def lines(self, hit: Mapping[str, Any]) -> list[str]:
        element = self._element(hit["element_ref"])
        return rerank_text(element).splitlines() if element is not None else []

    def units(self, hit: Mapping[str, Any], row: int | None) -> set[str] | None:
        """The source units of the table's fragments holding `row` (None: no row asked, or not a table)."""
        table = self._table(hit)
        if table is None or row is None:
            return None
        return {fragment.source_unit_id for fragment in table[1].fragments
                if fragment.row_range.start_row <= row <= fragment.row_range.end_row}

    def cell_readings(self, hit: Mapping[str, Any], row: int | None, column: int | None) -> list[str]:
        """Each cell of the hit's table starting in `row` and `column` (None: any), with its headers."""
        table = self._table(hit)
        if table is None:
            return []
        element, extension = table
        dataset = self.datasets.dataset(element)
        if dataset is not None:
            texts = self.datasets.cells(ElementRef.model_validate(hit["element_ref"]), element, dataset,
                                        rows=None if row is None else (row, row),
                                        columns=None if column is None else (column, column))
        else:
            texts = {(cell.row, cell.col): cell.value.raw or "" for cell in extension.cells
                     if (row is None or cell.row == row) and (column is None or cell.col == column)}
        headers = [cell for cell in extension.cells if cell.is_header]
        readings = []
        for (cell_row, cell_col), text in sorted(texts.items()):
            context = [header.value.raw or "" for header in headers
                       if (header.row, header.col) != (cell_row, cell_col)
                       and (_above(header, cell_row, cell_col) or _left(header, cell_row, cell_col))]
            readings.append(" ".join([*context, text]))
        return readings
