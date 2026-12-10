"""The source content of a hit's element inside the range an evidence names — one basis for every evidence.

An evidence is a source range (a document, a place, optionally rows, a column or an A1 range) and what must be
found inside it. `readings` gives what lies inside the range, however the element is stored:

- a table: its source cells, always — read from the element's grid (`representation` "grid"), or from the cells
  layer of its dataset (`representation` "dataset": a large table keeps only its header cells in the element, so a
  dataset that cannot be had is `Unreadable`, never read as a grid; a small dataset table keeps every cell in the
  element and is read from them) — never the table's summary text or its records. A cell
  is read with what names it, so one `contains_line` can name a row, a column and a value (`labels`): the header
  cells above it whose columns they span (the table's header band: the cells the structure analysis marked as
  headers above the first data row — a cross tab's column headers included, which its records layer turns into
  rows), and the cells left of it whose rows they span that name the row: the cells marked as headers and the
  cells of the columns the analysis found to hold row headers (`role` of the dataset's columns). Spans are the
  source's: a row header merged over several rows names each of them. What names a cell comes from the table's own
  storage (the cells layer, whole), never from the element's `axes`, which are not extended when the dataset's
  rows are. The range is cut to the rows of the table's fragments on the evidence's pages or slides, then to the
  evidence's row, column and A1 range (a sheet cell's position is the table's origin plus its table position). A
  range is read in tiles that stay under the read limit of the cells layer (`datasets.access.MAX_CELLS`), and a
  read the store cuts — by count, or by refusing a result over its size or cell length limits (`QUERY_LIMIT`) — is
  split until every part was read whole; a piece the store cannot return even alone is `Unreadable` (the evidence
  is not judged, and the case says so);
- any other element: the lines of its text (`search.service.rerank_text`) — but never for an evidence that names
  a row or a column: a cell is only in an element that has cells.

A hit's excerpt is a view cut to where the search matched and is never the basis.
"""
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, NamedTuple

from indexer.contract.datasets import TableDataset
from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableExtension
from indexer.contract.values import ElementRef
from indexer.datasets.access import MAX_CELLS, DatasetAccess, keeps_all_cells
from indexer.datasets.errors import QUERY_LIMIT, DatasetQueryError
from indexer.datasets.query import HEADER_ROLES
from indexer.evaluation.cases import Evidence, a1_bounds
from indexer.evaluation.session import Unreadable
from indexer.search.service import rerank_text
from indexer.store.model.coordinates import table_origin
from indexer.store.model.interface import ModelStore

Window = tuple[int, int, int | None, int | None]  # rows (first, last), columns (first, last) | None: all


class Named(NamedTuple):
    """A cell that may name others, with the rows and columns it spans."""
    row: int
    col: int
    row_span: int
    col_span: int
    text: str


def labels(row: int, col: int, band: Sequence[Named], named: Sequence[Named]) -> list[str]:
    """What names the cell at (`row`, `col`): the cells of `band` that end above it and span its column, then the
    cells of `named` that end left of it and span its row (column headers first, row headers in column order). A
    header cell is read alone: the cells of the band name the data below them, not each other."""
    if any(cell.row <= row < cell.row + cell.row_span for cell in band):
        return []
    above = [cell.text for cell in band
             if cell.row + cell.row_span - 1 < row and cell.col <= col < cell.col + cell.col_span]
    left = sorted((cell for cell in named if cell.row <= row < cell.row + cell.row_span
                   and cell.col + cell.col_span - 1 < col), key=lambda cell: (cell.col, cell.row))
    return [text for text in (*above, *(cell.text for cell in left)) if text]


class ElementContent:
    def __init__(self, models: ModelStore, datasets: DatasetAccess):
        self.models, self.datasets = models, datasets
        self._elements: dict[tuple[str, int, str], Element | None] = {}
        self._bands: dict[tuple[str, int, int], list[Named]] = {}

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
        """The cells of a window in tiles of fewer than MAX_CELLS cells, each with its labels."""
        first, last, first_col, last_col = window
        first_col = 0 if first_col is None else first_col
        last_col = extension.column_count - 1 if last_col is None else last_col
        width = min(last_col - first_col + 1, MAX_CELLS - 1)
        height = max(1, (MAX_CELLS - 1) // max(width, 1))
        dataset = self.datasets.dataset(element)
        if dataset is None and extension.representation == "dataset" and not keeps_all_cells(element):
            # a large dataset table's element holds its header cells only: its body is in the dataset, and a
            # dataset that cannot be had now (a failed catalog read, not ready) is a source we cannot read — never
            # the element's remaining cells (a small one keeps every cell, and is read from them)
            raise Unreadable("the dataset of the source table cannot be read")
        ref = ElementRef.model_validate(hit["element_ref"])
        grid = texts = None
        row_headers: list[int] = []
        if dataset is None:  # a grid table holds all of its cells
            grid = [Named(cell.row, cell.col, cell.row_span, cell.col_span, cell.value.raw or "")
                    for cell in extension.cells if cell.is_header]
            data_start = min((cell.row for cell in extension.cells if not cell.is_header), default=0)
            band = [cell for cell in grid if cell.row < data_start]
            texts = {(cell.row, cell.col): cell.value.raw or "" for cell in extension.cells}
        else:
            row_headers = sorted({col for column in dataset.columns if column.role in HEADER_ROLES
                                  for col in column.src_cols})
        for top in range(first, last + 1, height):
            bottom = min(top + height - 1, last)
            named = grid if dataset is None else [
                Named(*cell) for cell in self._context(dataset, (top, bottom), row_headers)]
            for left in range(first_col, last_col + 1, width):
                right = min(left + width - 1, last_col)
                if dataset is not None:
                    band = self._band(dataset, (left, right))
                if dataset is None:
                    tile = {key: text for key, text in texts.items()
                            if top <= key[0] <= bottom and left <= key[1] <= right}
                else:
                    tile = self._cells(ref, element, dataset, (top, bottom), (left, right))
                for (row, col), text in sorted(tile.items()):
                    yield " ".join([*labels(row, col, band, named), text])

    @staticmethod
    def _limited(read):
        """`read()` as (found, cut): a refusal for the result's size or cell length is a cut like the count's."""
        try:
            return read()
        except DatasetQueryError as error:
            if error.code != QUERY_LIMIT:
                raise
            return None, True

    def _band(self, dataset: TableDataset, columns: tuple[int, int]) -> list[Named]:
        """The header band over `columns`, split by columns when the store cut the read."""
        key = (dataset.dataset_id, *columns)
        if key not in self._bands:
            found, cut = self._limited(lambda: self.datasets.header_band(dataset, columns))
            if not cut:
                self._bands[key] = [Named(int(row), int(col), int(row_span), int(col_span), text or "")
                                    for row, col, row_span, col_span, text in found]
            elif columns[0] == columns[1]:
                raise Unreadable("the header cells over a column of the source table cannot be read")
            else:
                middle = (columns[0] + columns[1]) // 2
                parts = [*self._band(dataset, (columns[0], middle)), *self._band(dataset, (middle + 1, columns[1]))]
                self._bands[key] = list(dict.fromkeys(parts))  # a header spanning both parts is one
        return self._bands[key]

    def _cells(self, ref: ElementRef, element: Element, dataset: TableDataset, rows: tuple[int, int],
               columns: tuple[int, int]) -> dict[tuple[int, int], str]:
        """The cells of a range from the dataset; a cut read is split until every part was read whole — a cut read
        is never taken for the range."""
        found, cut = self._limited(lambda: self.datasets.read_cells(ref, element, dataset, rows=rows,
                                                                    columns=columns))
        if not cut:
            return dict(found)
        if rows[0] < rows[1]:
            middle = (rows[0] + rows[1]) // 2
            parts = [((rows[0], middle), columns), ((middle + 1, rows[1]), columns)]
        elif columns[0] < columns[1]:
            middle = (columns[0] + columns[1]) // 2
            parts = [(rows, (columns[0], middle)), (rows, (middle + 1, columns[1]))]
        else:
            raise Unreadable("a cell of the source table cannot be read from the cells layer")
        return {key: text for part_rows, part_columns in parts
                for key, text in self._cells(ref, element, dataset, part_rows, part_columns).items()}

    def _context(self, dataset: TableDataset, rows: tuple[int, int], row_headers: Sequence[int]) -> list[tuple]:
        """The cells naming the rows (`DatasetAccess.row_context`), split by rows when the read was cut."""
        found, cut = self._limited(lambda: self.datasets.row_context(dataset, rows, row_headers))
        if not cut:
            return found
        if rows[0] == rows[1]:
            raise Unreadable("the cells naming a row of the source table cannot be read")
        middle = (rows[0] + rows[1]) // 2
        merged = {(cell[0], cell[1]): cell for part in ((rows[0], middle), (middle + 1, rows[1]))
                  for cell in self._context(dataset, part, row_headers)}
        return sorted(merged.values())
