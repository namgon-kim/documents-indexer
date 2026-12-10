"""The source content of a hit's element inside the range an evidence names — one basis for every evidence.

An evidence is a source range (a document, a place, optionally rows, a column or an A1 range) and what must be
found inside it. `readings` gives what lies inside the range, however the element is stored:

- a table: its source cells, always — read from the element's grid, or from the cells layer of its dataset (a
  large table keeps only its header cells in the element) — never the table's summary text. A cell is read with
  the column headers above it and the row headers left of it, so one `contains_line` can name a row, a column and a
  value. The range is cut to the rows of the table's fragments on the evidence's pages or slides, then to the
  evidence's row, column and A1 range (a sheet cell's position is the table's origin plus its table position);
- any other element: the lines of its text (`search.service.rerank_text`).

A hit's excerpt is a view cut to where the search matched and is never the basis. A range too large to read whole
(`datasets.access.MAX_CELLS` cells) stops the evaluation rather than being judged on part of it.
"""
from collections.abc import Mapping, Sequence
from typing import Any

from indexer.contract.enums import ElementType
from indexer.contract.model import Cell, Element, TableExtension
from indexer.contract.values import ElementRef
from indexer.datasets.access import MAX_CELLS, DatasetAccess
from indexer.evaluation.cases import Evidence, a1_bounds
from indexer.evaluation.session import EvaluationError
from indexer.search.service import rerank_text
from indexer.store.model.coordinates import table_origin
from indexer.store.model.interface import ModelStore

Window = tuple[int, int, int | None, int | None]  # rows (first, last), columns (first, last) | None: all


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

    def readings(self, hit: Mapping[str, Any], expected: Evidence, locations: Sequence[Mapping[str, Any]]
                 ) -> list[str]:
        """What lies in the evidence's source range; `locations`: the hit's locations that are the evidence's."""
        element = self._element(hit["element_ref"])
        if element is None:
            return []
        if element.element_type != ElementType.TABLE or element.extension is None:
            return rerank_text(element).splitlines()
        extension = TableExtension.model_validate(element.extension.data)
        units = {location["source_unit_id"] for location in locations}
        readings = []
        for window in self._windows(extension, expected, locations, units):
            readings += self._read(hit, element, extension, window)
        return readings

    @staticmethod
    def _windows(extension: TableExtension, expected: Evidence, locations: Sequence[Mapping[str, Any]],
                 units: set[str]) -> list[Window]:
        first_col = last_col = None
        row_cut = (0, float("inf"))
        if expected.column is not None:
            first_col = last_col = expected.column - 1
        if expected.row is not None:
            row_cut = (expected.row - 1, expected.row - 1)
        if expected.a1_range is not None:
            left, top, right, bottom = a1_bounds(expected.a1_range)
            origin_row, origin_col = table_origin(next((location.get("a1_range") for location in locations), None))
            row_cut = (max(row_cut[0], top - origin_row), min(row_cut[1], bottom - origin_row))
            first_col = max(first_col if first_col is not None else 0, left - origin_col)
            last_col = min(last_col if last_col is not None else float("inf"), right - origin_col)
        windows = []
        for fragment in extension.fragments:
            if fragment.source_unit_id not in units:
                continue
            first = max(fragment.row_range.start_row, row_cut[0])
            last = min(fragment.row_range.end_row, row_cut[1])
            if first <= last and (last_col is None or first_col <= last_col):
                windows.append((int(first), int(last), first_col, None if last_col is None else int(last_col)))
        return windows

    def _read(self, hit: Mapping[str, Any], element: Element, extension: TableExtension, window: Window
              ) -> list[str]:
        first, last, first_col, last_col = window
        dataset = self.datasets.dataset(element)
        if dataset is not None:
            texts = dict(self.datasets.cells(
                ElementRef.model_validate(hit["element_ref"]), element, dataset, rows=(first, last),
                columns=None if first_col is None else (first_col, last_col)))
            if len(texts) >= MAX_CELLS:
                raise EvaluationError("an evidence's source range is too large to read whole: name its rows, "
                                      "column or A1 range")
        else:
            texts = {(cell.row, cell.col): cell.value.raw or "" for cell in extension.cells
                     if first <= cell.row <= last and (first_col is None or first_col <= cell.col <= last_col)}
        headers = [cell for cell in extension.cells if cell.is_header]
        readings = []
        for (row, col), text in sorted(texts.items()):
            context = [header.value.raw or "" for header in headers
                       if (header.row, header.col) != (row, col) and (_above(header, row, col) or _left(header, row, col))]
            readings.append(" ".join([*context, text]))
        return readings

