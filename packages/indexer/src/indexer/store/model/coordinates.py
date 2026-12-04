"""Sheet cells in table coordinates (contract 2.5.2 `CellRange`: grid coordinates of the table element, 0-based,
ends included; 1.3 `a1_range`): a table's row 0 is its first sheet row and column 0 its first sheet column."""
from openpyxl.utils import coordinate_to_tuple

Origin = tuple[int, int]  # 1-based sheet (row, column) of the table's first cell


def table_origin(a1_range: str | None) -> Origin:
    """The sheet (row, column) of the first cell of an A1 range (`B3:F9` → (3, 2)); (1, 1) without a range."""
    if not a1_range:
        return 1, 1
    return coordinate_to_tuple(a1_range.split(":")[0].replace("$", ""))


def sheet_row_to_table(sheet_row: int, origin: Origin) -> int:
    """The table row of a 1-based sheet row."""
    return sheet_row - origin[0]


