"""Reading parser HTML content: readable text, list items and table grids.

Pure functions taken from the PoC parsing normalization (`parsing.normalization.readable`, `list_items_from`,
`cells_from`, `parse_table_html`) and table continuity (`table_continuity.column_headers`,
`header_signature`) so the type bundles do not depend on the old pipeline modules.
"""
import re
from dataclasses import dataclass
from html import unescape

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

BLOCK_TAGS = {"p", "li", "ul", "ol", "div", "caption", "figcaption", "table", "tr", "td", "th", "pre",
              "blockquote", "section", "h1", "h2", "h3", "h4", "h5", "h6"}
NON_CONTENT = {"script", "style", "iframe", "object", "template"}
_WHITE_SPACE = re.compile(r"(?:^|;)\s*white-space\s*:\s*(pre-wrap|break-spaces|pre)\s*(?:!important\s*)?(?:;|$)",
                          re.IGNORECASE)
# The parser's synthetic image marker, not a reference to an extracted asset.
_PLACEHOLDER = re.compile(r"!\[[^\]]*\]\(/image/placeholder(?:\?[^)]*)?\)", re.IGNORECASE)
MAX_TABLE_ROWS = 5000
MAX_TABLE_COLUMNS = 100
MAX_TABLE_CELLS = 25_000


def clean(text: str) -> str:
    return " ".join(text.split())


def parse_html(html: str) -> BeautifulSoup:
    """Parse without collapsing whitespace-only nodes inside cells, and drop non-content nodes."""
    soup = BeautifulSoup(html or "", "html.parser", preserve_whitespace_tags={"pre", "textarea", "td", "th"})
    for node in soup.find_all(list(NON_CONTENT)):
        node.decompose()
    return soup


def _preserves_whitespace(node: Tag) -> bool:
    return node.name in {"pre", "code"} or _WHITE_SPACE.search(node.get("style", "")) is not None


def readable(tag: Tag) -> str:
    """Text in source layout: block elements break lines, inline whitespace is kept once."""
    parts: list[str] = []
    block_break = False
    inline_space = ""
    stack = [(tag, any(_preserves_whitespace(parent) for parent in tag.parents), False)]
    while stack:
        node, preserve, close_block = stack.pop()
        if close_block:
            block_break, inline_space = True, ""
            continue
        if isinstance(node, Comment):
            continue
        if isinstance(node, NavigableString):
            value = str(node).replace("\r\n", "\n").replace("\r", "\n")
            if not preserve:
                if not value.strip():
                    if parts and not block_break and not parts[-1].endswith("\n"):
                        inline_space += " " if "\n" in value else value
                    continue
                value = re.sub(r"^(?:[ \t]*\n)+|(?:\n[ \t]*)+$", "", value)
            if block_break:
                if parts and not parts[-1].endswith("\n"):
                    parts.append("\n")
            elif inline_space:
                parts.append(inline_space)
            block_break, inline_space = False, ""
            parts.append(value)
            continue
        if not isinstance(node, Tag) or node.name in NON_CONTENT:
            continue
        if node.name == "br":
            parts.append("\n")
            block_break, inline_space = False, ""
            continue
        if node.name in BLOCK_TAGS:
            block_break, inline_space = True, ""
            stack.append((node, preserve, True))
        keep_space = preserve or _preserves_whitespace(node)
        stack.extend((child, keep_space, False) for child in reversed(node.contents))
    return "".join(parts)


def list_items(soup: Tag) -> list[dict]:
    """`<li>` texts with their ancestor item texts, in document order."""
    items = []
    paths: dict[int, list[str]] = {}
    for node in soup.find_all("li"):
        parent_path = paths.get(id(node.find_parent("li")), [])
        text = clean("".join(str(word) for word in node.strings if word.find_parent("li") is node))
        paths[id(node)] = [*parent_path, text] if text else parent_path
        if text:
            items.append({"ancestors": parent_path, "text": text})
    return items


def block_text(html: str, fallback: str = "") -> str:
    """Searchable text of a non-table block: list items keep their ancestry; fall back to the provider text."""
    soup = parse_html(html)
    if soup.find("table") is not None:
        text = readable(soup)
    else:
        items = list_items(soup)
        outside = any(str(word).strip() for word in soup.strings if not word.find_parent("li"))
        if items and not outside:
            text = "\n".join(" / ".join([*item["ancestors"], item["text"]]) for item in items)
        elif items:
            text = soup.get_text("\n", strip=True)
        else:
            text = " ".join(soup.stripped_strings)
    return text if text.strip() else unescape(fallback or "").strip()


def figure_text(html: str, provider_text: str = "") -> str:
    """Text found in or about an image: the HTML text, provider lines not already in it, and image alt texts.

    Simplified from `figure_text.figure_search_text`: unique source content is kept, synthetic markers dropped.
    """
    soup = parse_html(_PLACEHOLDER.sub("", html or ""))
    parts: list[str] = []
    seen: set[str] = set()
    for line in [*readable(soup).splitlines(), *_PLACEHOLDER.sub("", provider_text or "").splitlines(),
                 *(str(node.get("alt", "")) for node in soup.find_all("img"))]:
        value = clean(line)
        key = value.casefold()
        if value and key not in seen and not any(key in other for other in seen):
            seen.add(key)
            parts.append(value)
    return "\n".join(parts)


@dataclass(frozen=True)
class GridCell:
    """One source cell placed on the normalized grid (merged cells keep their top-left position)."""
    row: int
    column: int
    rows: int
    columns: int
    text: str
    header: bool
    scope: str

    @property
    def search_text(self) -> str:
        return clean(self.text)


def first_table(html: str) -> Tag | None:
    return parse_html(html).find("table")


def grid_cells(table: Tag) -> list[GridCell]:
    """Cells of the table's own rows on the normalized grid; [] when the markup cannot be placed safely."""
    rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
    if not rows or len(rows) > MAX_TABLE_ROWS:
        return []
    occupied: set[tuple[int, int]] = set()
    cells = []
    for row_index, row in enumerate(rows):
        column = 0
        for node in row.find_all(["td", "th"], recursive=False):
            while (row_index, column) in occupied:
                column += 1
            try:
                rowspan = int(node.get("rowspan", 1))
                colspan = int(node.get("colspan", 1))
            except ValueError:
                return []
            if not 1 <= rowspan <= len(rows) - row_index or not 1 <= colspan <= MAX_TABLE_COLUMNS - column:
                return []
            positions = {(r, c) for r in range(row_index, row_index + rowspan)
                         for c in range(column, column + colspan)}
            if occupied & positions or len(occupied) + len(positions) > MAX_TABLE_CELLS:
                return []
            occupied |= positions
            cells.append(GridCell(row_index, column, rowspan, colspan, readable(node), node.name == "th",
                                  str(node.get("scope", ""))))
            column += colspan
    return cells


def column_headers(cells: list[GridCell]) -> list[GridCell]:
    """Header cells that label columns: `scope=col`, or unscoped headers above the first data row."""
    first_data_row = min((cell.row for cell in cells if not cell.header), default=0)
    return [cell for cell in cells if cell.header and cell.search_text
            and (cell.scope in {"col", "colgroup"} or (not cell.scope and cell.row < first_data_row))]


def header_signature(headers: list[GridCell]) -> list[tuple[int, int, str]]:
    return [(cell.column, cell.columns, cell.search_text.casefold()) for cell in headers]
