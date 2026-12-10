"""What tools, search and the agent use of table datasets (design §12).

- `dataset(element)`: the ready dataset of a dataset table element, else None.
- `query(...)`: a model's SQL over resolved tables (`QueryService`).
- `cells(element, ...)`: source cells of a range — from the element when it keeps every cell (a small table),
  otherwise from the cells layer, at most `limit`.
- `candidates(element, values)`: cells whose normalized text contains one of the values (`search_key`): a superset
  of what an exact match finds there; the caller confirms each with its own matching rule. More than `limit`
  candidates is `CandidatesCut`: the caller cannot conclude about that table (an unconfirmed range).
- `notes(element, rows, cols)`: the footnote marks (`*`, `주1)`) values of the table carry, of the given source rows
  and columns or of all; what a mark means is in the table's footnotes (`footnote_of`).

Internal SQL is built from fixed text and quoted literals and goes through the same validation as model SQL.
"""
from collections.abc import Sequence
from dataclasses import dataclass

from indexer.contract.datasets import TableDataset
from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableExtension
from indexer.contract.query import TableQueryResult
from indexer.contract.values import ElementRef
from indexer.datasets.pool import QueryPool
from indexer.datasets.query import CELL_LAYOUT, QueryService, QueryTarget
from indexer.datasets.sandbox import QueryLimits
from indexer.store.datasets.interface import TableDatasetStore
from indexer.store.errors import StoreError
from indexer.store.objects.interface import ObjectStore
from indexer.tables.layers import search_key
from indexer.tables.values import parse_text

Cells = dict[tuple[int, int], str]
MAX_CELLS = 5000
MAX_NOTES = 20  # distinct footnote marks `notes` gives
MAX_NOTE_ROWS = 2000  # source rows `notes` reads


class CandidatesCut(Exception):
    """More candidate cells than the limit: the matches of the table cannot all be confirmed."""


def dataset_id_of(element: Element | None) -> str | None:
    if element is None or element.element_type != ElementType.TABLE or element.extension is None:
        return None
    data = element.extension.data
    return data.get("dataset_id") if data.get("representation") == "dataset" else None


def keeps_all_cells(element: Element) -> bool:
    """The element holds every source cell (a small table, design §6.5; contract 2.5.2).

    Read from the element's own cells: a large table's element keeps header cells only, a small table's keeps all, so
    a body cell in the element means it holds the source. Never from the dataset's records (`row_count`): they are
    not the source table (a cross tab has more records than rows, a table of unresolved structure has none). An
    element without body cells is read from the cells layer, which has every source cell of any table; its header
    cells come from the element in both cases."""
    extension = TableExtension.model_validate(element.extension.data)
    return any(not cell.is_header for cell in extension.cells)


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


@dataclass(frozen=True)
class LeadingCells:
    """What a read of a dataset's cells layer found (`DatasetAccess.leading_cells`), every value from the source
    cells: `cells` (`r, c, row_span, col_span, text, raw, header`) — the header cells and the data rows read whole;
    `data_rows`, the source table's data rows (its grid rows holding a value, never its SQL records); the first data
    row not read (`first_unread`: the first beyond those asked for, or the one a read limit cut), None when every
    data row was read; `last_row`, the table's last source row."""
    cells: tuple[tuple, ...]
    data_rows: int
    first_unread: int | None
    last_row: int


class DatasetAccess:
    def __init__(self, catalog: TableDatasetStore, objects: ObjectStore, pool: QueryPool | None = None,
                 limits: QueryLimits | None = None):
        self.catalog, self.objects = catalog, objects
        self.pool = pool or QueryPool()
        self.service = QueryService(objects, self.pool, limits)
        self._internal = QueryLimits(max_rows=MAX_CELLS, max_bytes=16 * 1024 * 1024)

    def close(self) -> None:
        self.pool.close()

    def dataset(self, element: Element | None) -> TableDataset | None:
        dataset_id = dataset_id_of(element)
        if dataset_id is None:
            return None
        try:
            dataset = self.catalog.get(dataset_id)
        except StoreError:
            return None
        return dataset if dataset.status == "ready" else None

    def query(self, targets: Sequence[QueryTarget], sql: str, interpretation: str) -> TableQueryResult:
        return self.service.run(targets, sql, interpretation)

    def _internal_read(self, ref: ElementRef, element: Element, dataset: TableDataset, sql: str
                       ) -> tuple[list[tuple], bool]:
        """(the rows, whether the internal limits cut them)."""
        service = QueryService(self.objects, self.pool, self._internal)
        result = service.run([QueryTarget("t", ref, element, dataset)], sql, "internal read")
        rows = [tuple(value.raw if value.raw is not None else "" for value in row) for row in result.rows]
        return rows, result.truncated

    def _internal_rows(self, ref: ElementRef, element: Element, dataset: TableDataset, sql: str) -> list[tuple]:
        return self._internal_read(ref, element, dataset, sql)[0]

    def cells(self, ref: ElementRef, element: Element, dataset: TableDataset, *,
              rows: tuple[int, int] | None = None, columns: tuple[int, int] | None = None,
              limit: int = MAX_CELLS) -> Cells:
        """Source cells of the range in table coordinates, headers included: all from the element when it keeps every
        cell, else all from the cells layer, at most `limit`. `read_cells` says whether the read was cut."""
        return self.read_cells(ref, element, dataset, rows=rows, columns=columns, limit=limit)[0]

    def read_cells(self, ref: ElementRef, element: Element, dataset: TableDataset, *,
                   rows: tuple[int, int] | None = None, columns: tuple[int, int] | None = None,
                   limit: int = MAX_CELLS) -> tuple[Cells, bool]:
        """(`cells`, whether cells of the range were left out: more than `limit`, or the internal limits of a read
        of the cells layer cut it). A caller that must see the whole range splits it when this is true."""
        extension = TableExtension.model_validate(element.extension.data)
        if keeps_all_cells(element):
            found = {(cell.row, cell.col): cell.value.raw or "" for cell in extension.cells
                     if (rows is None or rows[0] <= cell.row <= rows[1])
                     and (columns is None or columns[0] <= cell.col <= columns[1])}
            return dict(sorted(found.items())[:limit]), len(found) > limit
        # every source cell of the range from the cells layer, headers included: its `header` mark is the
        # analysis' (it may be wider than the element's `is_header`), so the element's header cells are not mixed in
        conditions = ["TRUE"]
        if rows is not None:
            conditions.append(f"_row BETWEEN {int(rows[0])} AND {int(rows[1])}")
        if columns is not None:
            conditions.append(f"col BETWEEN {int(columns[0])} AND {int(columns[1])}")
        sql = (f"SELECT _row, col, text FROM t__cells WHERE {' AND '.join(conditions)} "
               f"ORDER BY _row, col LIMIT {int(limit) + 1}")
        found, cut = self._internal_read(ref, element, dataset, sql)
        return ({(int(row), int(col)): text for row, col, text in found[:limit]}, cut or len(found) > limit)

    def leading_cells(self, dataset: TableDataset, rows: int) -> LeadingCells | None:
        """The header cells and the cells of the first `rows` data rows of a dataset's cells layer — each with its
        position, spans, shown text, stored value and header mark — with what the source says of the rest: how
        many data rows it has, the first one not read and its last row (contract 2.10, 3.13 #51: what a model reads
        of the table, and the rows it does not). The cells layer only (`QueryService.read_cells`); the SQL
        `records` layer is not read. At most `MAX_CELLS` cells are read: a row the cap cut is not read, and is the
        first unread row. None when even the header cells pass the cap."""
        cap = int(MAX_CELLS)
        columns = "_row, col, row_span, col_span, text, raw, header"
        # one row past each limit comes back, so a cut is told from a table that ends there
        reader = QueryService(self.objects, self.pool, QueryLimits(max_rows=cap + 1, max_bytes=16 * 1024 * 1024))
        headers, leading, [(data_rows, last_row)] = reader.read_cells(dataset, [
            f"SELECT {columns} FROM {CELL_LAYOUT} WHERE header ORDER BY _row, col LIMIT {cap + 1}",
            f"SELECT DISTINCT _row FROM {CELL_LAYOUT} WHERE NOT header ORDER BY _row LIMIT {int(rows) + 1}",
            (f"SELECT (SELECT COUNT(DISTINCT _row) FROM {CELL_LAYOUT} WHERE NOT header), "
             f"(SELECT MAX(_row + row_span - 1) FROM {CELL_LAYOUT})")])
        if len(headers) > cap:
            return None
        wanted = [int(row) for (row,) in leading[:int(rows)]]
        first_unread = int(leading[int(rows)][0]) if len(leading) > int(rows) else None
        body: list[tuple] = []
        if wanted:
            room = cap - len(headers)
            [body] = reader.read_cells(dataset, [(
                f"SELECT {columns} FROM {CELL_LAYOUT} WHERE NOT header AND _row BETWEEN {wanted[0]} AND {wanted[-1]} "
                f"ORDER BY _row, col LIMIT {room + 1}")])
            if len(body) > room:  # the cap cut a row: keep only the rows read whole before it
                first_unread = int(body[room][0])
                body = [row for row in body[:room] if int(row[0]) < first_unread]
        return LeadingCells(tuple(headers) + tuple(body), int(data_rows), first_unread,
                            int(last_row) if last_row is not None else -1)

    def _layout_read(self, dataset: TableDataset, sql: str) -> tuple[list[tuple], bool]:
        """(the rows of a read of the cells layer's layout view, whether `MAX_CELLS` cut it): one row past the cap
        comes back, so a cut is told from a table that ends there (as `leading_cells`). A read over the store's
        result size or cell length limits raises `DatasetQueryError` (`QUERY_LIMIT`), as every read here does."""
        cap = int(MAX_CELLS)
        reader = QueryService(self.objects, self.pool, QueryLimits(max_rows=cap + 1, max_bytes=16 * 1024 * 1024))
        [rows] = reader.read_cells(dataset, [f"{sql} LIMIT {cap + 1}"])
        return rows[:cap], len(rows) > cap

    def header_band(self, dataset: TableDataset, columns: tuple[int, int] | None = None) -> tuple[list[tuple], bool]:
        """The header cells above the table's first data row — the column headers, whatever the layout of its records
        — as `(_row, col, row_span, col_span, text)`, those spanning a column of `columns` (None: all), with whether
        the cap or the store's limits cut them. The cells layer only."""
        spanning = "" if columns is None else f" AND col <= {int(columns[1])} AND col + col_span > {int(columns[0])}"
        return self._layout_read(dataset, (
            f"SELECT _row, col, row_span, col_span, text FROM {CELL_LAYOUT} WHERE header{spanning} AND _row < "
            f"(SELECT COALESCE(MIN(_row), 9223372036854775807) FROM {CELL_LAYOUT} WHERE NOT header) "
            "ORDER BY _row, col"))

    def row_context(self, dataset: TableDataset, rows: tuple[int, int], row_header_columns: Sequence[int]
                    ) -> tuple[list[tuple], bool]:
        """The cells that name the rows `rows`: those of the layer's header mark, and those covering a column the
        structure analysis found to hold row headers — each as `(_row, col, row_span, col_span, text)`, a cell
        that starts above the rows and spans into them included (a merged row header), with whether the cap cut
        them. The cells layer only."""
        covering = "".join(f" OR (col <= {int(col)} AND col + col_span > {int(col)})" for col in row_header_columns)
        return self._layout_read(dataset, (
            f"SELECT _row, col, row_span, col_span, text FROM {CELL_LAYOUT} WHERE _row <= {int(rows[1])} "
            f"AND _row + row_span > {int(rows[0])} AND (header{covering}) ORDER BY _row, col"))

    def candidates(self, ref: ElementRef, element: Element, dataset: TableDataset, values: Sequence[str],
                   limit: int = MAX_CELLS) -> Cells:
        keys = [key for key in {search_key(value) for value in values} if key]
        if not keys:
            return {}
        if keeps_all_cells(element):
            extension = TableExtension.model_validate(element.extension.data)
            return {(cell.row, cell.col): cell.value.raw or "" for cell in extension.cells
                    if any(key in search_key(cell.value.raw or "") for key in keys)}
        predicate = " OR ".join(f"contains(norm, {_literal(key)})" for key in keys)
        sql = f"SELECT _row, col, text FROM t__cells WHERE {predicate} ORDER BY _row, col LIMIT {int(limit) + 1}"
        rows, truncated = self._internal_read(ref, element, dataset, sql)
        if truncated or len(rows) > limit:
            raise CandidatesCut(f"more than {limit} candidate cells")
        return {(int(row), int(col)): text for row, col, text in rows}

    def notes(self, ref: ElementRef, element: Element, dataset: TableDataset, rows: set[int] | None = None,
              cols: set[int] | None = None) -> tuple[list[str], bool]:
        """(the distinct footnote marks of the values in `rows` and `cols` — all when None —, whether all were
        read). A table whose dataset keeps no marks (`note_marks`) is not read. More than `MAX_NOTE_ROWS` rows or
        `MAX_NOTES` marks are cut."""
        if not dataset.note_marks:
            return [], True
        if rows is None and cols is None:
            return dataset.note_marks[:MAX_NOTES], len(dataset.note_marks) <= MAX_NOTES
        complete = rows is None or len(rows) <= MAX_NOTE_ROWS
        if rows is not None:
            rows = set(sorted(rows)[:MAX_NOTE_ROWS])
        if (rows is not None and not rows) or (cols is not None and not cols):
            return [], complete
        if keeps_all_cells(element):
            extension = TableExtension.model_validate(element.extension.data)
            found = sorted({note for cell in extension.cells if not cell.is_header
                            and (rows is None or cell.row in rows) and (cols is None or cell.col in cols)
                            for note in [cell.note or parse_text(cell.value.raw).note] if note})
        else:
            col_filter = "" if cols is None else f" AND col IN ({', '.join(str(int(col)) for col in sorted(cols))})"
            sql = (f"SELECT DISTINCT note FROM t__cells WHERE note IS NOT NULL AND NOT header{_row_filter(rows)}"
                   f"{col_filter} ORDER BY note LIMIT {MAX_NOTES + 1}")
            found = [str(row[0]) for row in self._internal_rows(ref, element, dataset, sql)]
        return found[:MAX_NOTES], complete and len(found) <= MAX_NOTES


def _row_filter(rows: set[int] | None) -> str:
    return "" if rows is None else f" AND _row IN ({', '.join(str(int(row)) for row in sorted(rows))})"


def shared_access(stores) -> DatasetAccess | None:
    """The dataset access of a store set (`IngestionStores`: `table_datasets`, `objects`), one per set: its query
    processes start on first use and serve every caller of the process."""
    found = getattr(stores, "_dataset_access", None)
    if found is None and getattr(stores, "table_datasets", None) is not None:
        found = DatasetAccess(stores.table_datasets, stores.objects)
        stores._dataset_access = found
    return found


def close_shared(stores) -> None:
    """Stop the query processes of a store set's dataset access, if it started any (process shutdown)."""
    found = getattr(stores, "_dataset_access", None)
    if found is not None:
        found.close()
