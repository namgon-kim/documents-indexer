"""Dataset rows and columns in table coordinates (contract 2.5.2 `CellRange`: grid coordinates of the table
element, 0-based, ends included; 1.3 `a1_range`).

A dataset table element keeps its full grid (header rows included), so its row 0 is the table's first sheet row
and its column 0 the table's first sheet column — the first cell of the element's (= the dataset's)
`source_location.a1_range`. A dataset row is placed by its `source_row`, a column by its `source_column`
(the dataset `row_index` counts data rows only and is not a table row). Pure functions: every query range and
exact-match occurrence of a dataset converts here.
"""
from openpyxl.utils import column_index_from_string, coordinate_to_tuple

from indexer.contract.model import DatasetColumn, DatasetRow

Origin = tuple[int, int]  # 1-based sheet (row, column) of the table's first cell


def table_origin(a1_range: str | None) -> Origin:
    """The sheet (row, column) of the first cell of an A1 range (`B3:F9` → (3, 2)); (1, 1) without a range."""
    if not a1_range:
        return 1, 1
    return coordinate_to_tuple(a1_range.split(":")[0].replace("$", ""))


def sheet_row_to_table(sheet_row: int, origin: Origin) -> int:
    """The table row of a 1-based sheet row."""
    return sheet_row - origin[0]


def table_row(row: DatasetRow, origin: Origin) -> int:
    """The table row of a dataset row (by its sheet row)."""
    return sheet_row_to_table(row.source_row, origin)


def table_column(column: DatasetColumn, origin: Origin) -> int:
    """The table column of a dataset column (by its sheet column; its ordinal when it has none)."""
    if column.source_column is None:
        return column.ordinal
    return column_index_from_string(column.source_column) - origin[1]


def sheet_cell(row: DatasetRow, column: DatasetColumn) -> str | None:
    """The sheet cell (A1) of a dataset value; None when the column has no sheet column."""
    return f"{column.source_column}{row.source_row}" if column.source_column else None
