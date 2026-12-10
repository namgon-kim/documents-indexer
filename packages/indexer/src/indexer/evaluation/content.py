"""The source content of a hit's element inside the range an evidence names — one basis for every evidence.

An evidence is a source range (a document, a place, optionally rows, a column or an A1 range) and what must be
found inside it. `readings` gives what lies inside the range, however the element is stored:

- a table: its source cells, always — read from the element's grid, or from the cells layer of its dataset (a
  large table keeps only its header cells in the element) — never the table's summary text. A cell is read with
  the labels of the table's axis nodes whose span covers it (`TableExtension.axes`, the structure analysis the
  table already carries: column and row headers, merged and multi-level ones included), so one `contains_line`
  can name a row, a column and a value. The range is cut to the rows of the table's fragments on the evidence's
  pages or slides, then to the evidence's row, column and A1 range (a sheet cell's position is the table's origin
  plus its table position). A range is read in tiles that stay under the read limit of the cells layer
  (`datasets.access.MAX_CELLS`), so a large table is judged whole like a small one;
- any other element: the lines of its text (`search.service.rerank_text`) — but never for an evidence that names
  a row or a column: a cell is only in an element that has cells.

A hit's excerpt is a view cut to where the search matched and is never the basis.
"""
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from indexer.contract.enums import ElementType
from indexer.contract.model import AxisNode, Element, TableExtension
from indexer.contract.values import ElementRef
from indexer.datasets.access import MAX_CELLS, DatasetAccess
from indexer.evaluation.cases import Evidence, a1_bounds
from indexer.search.service import rerank_text
from indexer.store.model.coordinates import table_origin
from indexer.store.model.interface import ModelStore

Window = tuple[int, int, int | None, int | None]  # rows (first, last), columns (first, last) | None: all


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
                 ) -> Iterator[str]:
        """What lies in the evidence's source range; `locations`: the hit's locations that are the evidence's."""
        element = self._element(hit["element_ref"])
        if element is None:
            return
        if element.element_type != ElementType.TABLE or element.extension is None:
            if expected.row is None and expected.column is None:
                yield from rerank_text(element).splitlines()
            return
        extension = TableExtension.model_validate(element.extension.data)
        units = {location["source_unit_id"] for location in locations}
        for window in self._windows(extension, expected, locations, units):
            yield from self._read(hit, element, extension, window)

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
              ) -> Iterator[str]:
        """The cells of a window in tiles of fewer than MAX_CELLS cells, each with its axis labels."""
        first, last, first_col, last_col = window
        first_col = 0 if first_col is None else first_col
        last_col = extension.column_count - 1 if last_col is None else last_col
        width = min(last_col - first_col + 1, MAX_CELLS - 1)
        height = max(1, (MAX_CELLS - 1) // max(width, 1))
        dataset = self.datasets.dataset(element)
        ref = ElementRef.model_validate(hit["element_ref"])
        for top in range(first, last + 1, height):
            bottom = min(top + height - 1, last)
            for left in range(first_col, last_col + 1, width):
                right = min(left + width - 1, last_col)
                if dataset is not None:
                    texts = self.datasets.cells(ref, element, dataset, rows=(top, bottom), columns=(left, right))
                else:
                    texts = {(cell.row, cell.col): cell.value.raw or "" for cell in extension.cells
                             if top <= cell.row <= bottom and left <= cell.col <= right}
                for (row, col), text in sorted(texts.items()):
                    yield " ".join([*(node.label for node in extension.axes if _covers(node, row, col)), text])


def _covers(node: AxisNode, row: int, col: int) -> bool:
    span = node.span
    return span.start_row <= row <= span.end_row and span.start_col <= col <= span.end_col
