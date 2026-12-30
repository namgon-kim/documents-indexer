"""The common grid every format's table extractor produces (design §3).

A `TableGrid` holds the source cells on a normalized grid: a merged cell keeps its top-left position and spans;
positions it covers hold no cell of their own. `source` locates a cell in the original (`{"sheet", "a1"}`,
`{"page", "bbox"}`, `{"block", "tr", "tc"}`, ...). Cells from a parser (`origin="parser"`) are `degraded`
(contract 2.5.2).
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from indexer.tables.values import Parsed


@dataclass(frozen=True, kw_only=True)
class GridCell:
    row: int
    col: int
    row_span: int = 1
    col_span: int = 1
    text: str
    raw: str | None = None              # the stored value when it differs from the text shown
    typed: Parsed | None = None         # the value a typed source gives (XLSX), not read from text
    header: bool | None = None          # the source marks the cell as a header (th, tblHeader, firstRow, ...)
    scope: str | None = None            # `row` / `col` of an HTML header cell
    hidden: bool = False
    source: Mapping[str, Any] = field(default_factory=dict)
    quality: Literal["accepted", "degraded"] = "accepted"
    note: str | None = None
    formula: str | None = None
    formula_state: Literal["cached", "not_calculated"] | None = None


@dataclass(frozen=True, kw_only=True)
class GridFragment:
    """One page's part of a table merged across pages (design §4)."""
    page: int | None
    first_row: int
    last_row: int
    bbox: tuple[float, float, float, float] | None = None
    confidence: float | None = None


@dataclass(frozen=True, kw_only=True)
class GridSignals:
    header_rows: int | None = None          # header rows the source declares (Excel table, repeated DOCX rows); 0:
    #                                       the source declares none (a CSV nobody said has a header); None: not told
    totals_rows: int = 0                    # totals rows the source declares at the bottom (Excel table)
    # every column of the grid is a column of the source (a delimited file): kept whatever its values
    source_columns: bool = False
    hidden_rows: frozenset[int] = frozenset()
    hidden_cols: frozenset[int] = frozenset()


@dataclass(frozen=True, kw_only=True)
class TableGrid:
    rows: int
    cols: int
    cells: tuple[GridCell, ...]
    origin: Literal["source", "parser"]
    route: str | None = None
    provider: str | None = None
    caption: str | None = None
    location: Mapping[str, Any] = field(default_factory=dict)
    fragments: tuple[GridFragment, ...] = ()
    signals: GridSignals = field(default_factory=GridSignals)

    def anchors(self) -> list[list[GridCell | None]]:
        """Each grid position mapped to the cell that covers it (a merged cell covers all its positions)."""
        placed: list[list[GridCell | None]] = [[None] * self.cols for _ in range(self.rows)]
        for cell in self.cells:
            for row in range(cell.row, min(self.rows, cell.row + cell.row_span)):
                for col in range(cell.col, min(self.cols, cell.col + cell.col_span)):
                    placed[row][col] = cell
        return placed


def merge_grids(parts: Sequence[tuple[TableGrid, int | None]]) -> TableGrid:
    """One table split across pages (design §4 쪽 넘김 병합): the parts in order, `(grid, page)`. A continuation's
    leading rows that repeat the first part's header (every cell a header, same texts) are dropped; each part
    becomes a `GridFragment` of the merged grid. The caller links only parts whose width and header agree."""
    first, _ = parts[0]
    header_rows = _header_texts(first)
    cells: list[GridCell] = []
    fragments: list[GridFragment] = []
    offset = 0
    hidden: set[int] = set()
    for index, (grid, page) in enumerate(parts):
        skip = 0
        if index:
            texts = _header_texts(grid)
            while skip < len(texts) and skip < len(header_rows) and texts[skip] == header_rows[skip]:
                skip += 1
        for cell in grid.cells:
            if cell.row < skip:
                continue
            cells.append(replace(cell, row=cell.row - skip + offset))
        rows = grid.rows - skip
        hidden |= {row - skip + offset for row in grid.signals.hidden_rows if row >= skip}
        fragments.append(GridFragment(page=page, first_row=offset, last_row=offset + rows - 1))
        offset += rows
    return replace(first, rows=offset, cols=max(grid.cols for grid, _ in parts), cells=tuple(cells),
                   fragments=tuple(fragments), signals=replace(first.signals, hidden_rows=frozenset(hidden)))


def _header_texts(grid: TableGrid) -> list[tuple[str, ...]]:
    """The leading rows whose every cell is a header, as their texts."""
    rows: list[tuple[str, ...]] = []
    for row in range(grid.rows):
        cells = sorted((cell for cell in grid.cells if cell.row == row), key=lambda cell: cell.col)
        if not cells or not all(cell.header for cell in cells):
            break
        rows.append(tuple(cell.text.strip() for cell in cells))
    return rows
