"""Grids built from HTML markup or plain text rows, for the table tests."""
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from bs4 import BeautifulSoup, NavigableString, Tag
from indexer.tables.grid import GridCell, GridSignals, TableGrid

MAX_CELLS = 50_000_000
_SPACE = re.compile(r"[ \t\r\f\v]+")
_BLOCKS = {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}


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
