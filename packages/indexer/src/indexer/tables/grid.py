"""The common grid every format's table extractor produces (design §3).

A `TableGrid` holds the source cells on a normalized grid: a merged cell keeps its top-left position and spans;
positions it covers hold no cell of their own. `source` locates a cell in the original (`{"sheet", "a1"}`,
`{"page", "bbox"}`, `{"block", "tr", "tc"}`, ...). Cells from a parser (`origin="parser"`) are `degraded`
(contract 2.5.2).
"""
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from bs4 import BeautifulSoup, NavigableString, Tag

from indexer.tables.values import Parsed

MAX_CELLS = 50_000_000  # one table; larger tables fail on their own (design §3.3)
_SPACE = re.compile(r"[ \t\r\f\v]+")
_BLOCKS = {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}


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
    # the source is a record format (CSV, TSV): every row that is not blank is a record. What a document table
    # allows itself to infer from how a row looks — a title row, a repeated header, a totals row — is not applied
    records: bool = False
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


def cell_text(node: Tag) -> str:
    """The visible text of an HTML cell: blocks and `<br>` become line breaks, other spaces collapse."""
    parts: list[str] = []

    def walk(element) -> None:
        for child in element.children:
            if isinstance(child, NavigableString):
                parts.append(str(child))
            elif isinstance(child, Tag):
                if child.name in {"script", "style"}:
                    continue
                if child.name in _BLOCKS:
                    parts.append("\n")
                walk(child)
                if child.name in _BLOCKS and child.name != "br":
                    parts.append("\n")

    walk(node)
    lines = (_SPACE.sub(" ", line).strip() for line in "".join(parts).split("\n"))
    return "\n".join(line for line in lines if line)


def grid_from_html(html: str | Tag, *, origin: Literal["source", "parser"], route: str | None = None,
                   provider: str | None = None, page: int | None = None,
                   location: Mapping[str, Any] | None = None) -> TableGrid | None:
    """The first table of the markup on the grid; None when there is no table or spans cannot be placed.

    Nested tables are not part of the grid (their cells belong to the nested table); their text stays in the
    outer cell."""
    table = html if isinstance(html, Tag) and html.name == "table" else \
        (html if isinstance(html, Tag) else BeautifulSoup(html, "html.parser")).find("table")
    if table is None:
        return None
    caption_node = table.find("caption")
    caption = cell_text(caption_node) if caption_node and caption_node.find_parent("table") is table else None
    rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
    occupied: set[tuple[int, int]] = set()
    cells: list[GridCell] = []
    width = 0
    quality: Literal["accepted", "degraded"] = "degraded" if origin == "parser" else "accepted"
    for index, row in enumerate(rows):
        col = 0
        for node in row.find_all(["td", "th"], recursive=False):
            while (index, col) in occupied:
                col += 1
            try:
                row_span = max(1, int(node.get("rowspan", 1) or 1))
                col_span = max(1, int(node.get("colspan", 1) or 1))
            except ValueError:
                return None
            row_span = min(row_span, len(rows) - index)
            positions = {(r, c) for r in range(index, index + row_span) for c in range(col, col + col_span)}
            if occupied & positions or len(occupied) + len(positions) > MAX_CELLS:
                return None
            occupied |= positions
            source = {"tr": index, "tc": col}
            if page is not None:
                source["page"] = page
            cells.append(GridCell(row=index, col=col, row_span=row_span, col_span=col_span, text=cell_text(node),
                                  header=True if node.name == "th" else None,
                                  scope=str(node.get("scope")) if node.get("scope") else None,
                                  source=source, quality=quality))
            col += col_span
            width = max(width, col)
    if not cells:
        return None
    width = max([width] + [c + 1 for _, c in occupied])
    return TableGrid(rows=len(rows), cols=width, cells=tuple(cells), origin=origin, route=route,
                     provider=provider, caption=caption, location=dict(location or {}))


def grid_from_rows(rows: Sequence[Sequence[str]], *, origin: Literal["source", "parser"] = "source",
                   header_rows: int | None = None, caption: str | None = None,
                   sources: Iterable[Mapping[str, Any]] | None = None, **extra) -> TableGrid:
    """A grid of plain text rows without merges (Markdown tables, tests)."""
    width = max((len(row) for row in rows), default=0)
    cells = []
    for r, row in enumerate(rows):
        for c in range(width):
            text = row[c] if c < len(row) else ""
            cells.append(GridCell(row=r, col=c, text=text,
                                  header=True if header_rows is not None and r < header_rows else None,
                                  source={"tr": r, "tc": c},
                                  quality="degraded" if origin == "parser" else "accepted"))
    signals = GridSignals(header_rows=header_rows)
    return TableGrid(rows=len(rows), cols=width, cells=tuple(cells), origin=origin, caption=caption,
                     signals=signals, **extra)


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
