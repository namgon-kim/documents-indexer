"""The words of a PDF's pages as the file holds them (read with pdfium: each character, where it stands and whether it
is shown), put into the layout model's blocks (`pdf_blocks`) as text elements.

No character is dropped: one no block holds goes into an element of its own, whose place in the text is not known
(`_no_flow`), and text drawn invisibly (render mode 3, an OCR layer laid over a picture) is kept apart (`_ocr_layer`).
"""
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from html import escape
from typing import Any

import pypdfium2.raw as pdfium_c

from indexer.ingestion.routes.pdf_blocks import Block, Cell

# Docling's labels as element categories (`model_build.TEXT_ROLES`); any other label is body text. A table with cells
# is read as a table (`_table`); one without is not body text either.
_CATEGORIES = {"title": "heading1", "section_header": "heading1", "list_item": "list", "caption": "caption",
               "footnote": "footnote", "page_header": "page_header", "page_footer": "page_footer",
               "document_index": "index", "table": "table_text", "code": "code"}
_SCALE = 100  # device units per point: `FPDF_PageToDevice` gives integers
_HYPHENS = {0x02, 0xFFFE}  # how pdfium gives a hyphen that breaks a word at the end of a line


@dataclass(frozen=True)
class Char:
    text: str
    box: tuple[float, float, float, float] | None  # left, top, right, bottom as the page is shown; None for spacing
    hidden: bool = False


@dataclass(frozen=True)
class Line:
    text: str
    left: float
    right: float
    height: float  # of the line's characters: the type size as drawn
    y: float  # bottom of the line, from the top of the page


def page_chars(page) -> list[Char]:
    """The characters of a `pypdfium2.PdfPage`, in the order the file gives them; boxes are in the page as shown
    (rotation and crop box applied), origin at the top left. The caller holds `PDFIUM_LOCK`."""
    width, height = page.get_size()
    text = page.get_textpage()
    try:
        chars: list[Char] = []
        pending = 0  # the first half of a surrogate pair
        for index in range(text.count_chars()):
            code = pdfium_c.FPDFText_GetUnicode(text, index)
            if 0xD800 <= code < 0xDC00:
                pending = code
                continue
            if pending and 0xDC00 <= code < 0xE000:
                code = 0x10000 + ((pending - 0xD800) << 10) + (code - 0xDC00)
            pending = 0
            value = "-" if code in _HYPHENS else chr(code) if code else ""
            if 0xFB00 <= code <= 0xFB06:  # a ligature is its letters (contract 3.6); pdfium splits only some itself
                value = unicodedata.normalize("NFKC", value)
            if not value:
                continue
            if value.isspace():
                chars.append(Char("\n" if value in "\r\n" else " ", None))
                continue
            left, bottom, right, top = text.get_charbox(index, loose=True)
            corners = [_shown(page, width, height, x, y) for x in (left, right) for y in (bottom, top)]
            xs, ys = [x for x, _ in corners], [y for _, y in corners]
            item = pdfium_c.FPDFText_GetTextObject(text, index)
            hidden = bool(item) and pdfium_c.FPDFTextObj_GetTextRenderMode(item) == 3
            chars.append(Char(value, (min(xs), min(ys), max(xs), max(ys)), hidden))
        return chars
    finally:
        text.close()


def _shown(page, width: float, height: float, x: float, y: float) -> tuple[float, float]:
    device_x, device_y = pdfium_c.c_int(), pdfium_c.c_int()
    pdfium_c.FPDF_PageToDevice(page, 0, 0, int(width * _SCALE), int(height * _SCALE), 0, x, y, device_x, device_y)
    return device_x.value / _SCALE, device_y.value / _SCALE


def _owner(char: Char, blocks: Sequence[Block]) -> int | None:
    """The block a character stands in: the smallest of those around its centre."""
    left, top, right, bottom = char.box
    x, y = (left + right) / 2, (top + bottom) / 2
    return min((index for index, block in enumerate(blocks) if block.holds(x, y)),
               key=lambda index: blocks[index].area, default=None)


def _inside_picture(block: Block, blocks: Sequence[Block]) -> bool:
    left, top, right, bottom = block.box
    x, y = (left + right) / 2, (top + bottom) / 2
    return any(other.label == "picture" and other.holds(x, y) for other in blocks)


def _lines(chars: Sequence[Char], indices: Sequence[int], owned: set[int]) -> list[Line]:
    """The lines of the characters at `indices` (in file order). Between two of them the file's own spacing is kept;
    where other characters come in between, what follows is on a line of its own."""
    rows: list[list[tuple[str, tuple | None]]] = [[]]
    previous = None
    for index in indices:
        if previous is not None:
            between = range(previous + 1, index)
            spacing = [chars[i].text for i in between if chars[i].box is None]
            if "\n" in spacing or any(i in owned for i in between):
                rows.append([])
            elif spacing:
                rows[-1].append((" ", None))
        rows[-1].append((chars[index].text, chars[index].box))
        previous = index
    lines = []
    for row in rows:
        boxes = [box for _, box in row if box]
        if boxes:
            lines.append(Line("".join(value for value, _ in row), min(b[0] for b in boxes), max(b[2] for b in boxes),
                              max(b[3] - b[1] for b in boxes), max(b[3] for b in boxes)))
    return lines


def _grid(cells: Sequence[Cell]) -> list[list[int]] | None:
    """The cells that start in each row, in column order, with -1 for a place none covers; None when two cells cover
    the same place, which markup cannot say."""
    rows = max(cell.rows[1] for cell in cells)
    columns = max(cell.columns[1] for cell in cells)
    taken: dict[tuple[int, int], int] = {}
    for index, cell in enumerate(cells):
        for place in ((r, c) for r in range(*cell.rows) for c in range(*cell.columns)):
            if place in taken:
                return None
            taken[place] = index
    return [[taken.get((r, c), -1) for c in range(columns)
             if (r, c) not in taken or (cells[taken[r, c]].rows[0], cells[taken[r, c]].columns[0]) == (r, c)]
            for r in range(rows)]


def _table(chars: Sequence[Char], indices: Sequence[int], cells: Sequence[Cell], owned: set[int]
           ) -> tuple[str, str, list[int], list[int]] | None:
    """(markup, text, the characters in cells, those in none) of a table; None when its cells make no grid or hold
    nothing."""
    grid = _grid(cells) if cells else None
    if grid is None:
        return None
    held: dict[int, list[int]] = {}
    outside: list[int] = []
    for index in indices:
        left, top, right, bottom = chars[index].box
        x, y = (left + right) / 2, (top + bottom) / 2
        around = [at for at, cell in enumerate(cells) if cell.box and cell.box[0] - 1 <= x <= cell.box[2] + 1
                  and cell.box[1] - 1 <= y <= cell.box[3] + 1]
        if around:
            held.setdefault(min(around, key=lambda at: (cells[at].box[2] - cells[at].box[0])
                                * (cells[at].box[3] - cells[at].box[1])), []).append(index)
        else:
            outside.append(index)
    if not held:
        return None
    texts = {at: "\n".join(line.text for line in _lines(chars, found, owned)) for at, found in held.items()}

    def markup(at: int) -> str:
        if at < 0:
            return "<td></td>"
        cell = cells[at]
        spans = "".join(f' {name}="{end - start}"' for name, (start, end) in
                        (("rowspan", cell.rows), ("colspan", cell.columns)) if end - start > 1)
        tag = "th" if cell.header else "td"
        return f"<{tag}{spans}>{escape(texts.get(at, '')).replace(chr(10), '<br>')}</{tag}>"

    html = "<table>" + "".join(f"<tr>{''.join(markup(at) for at in row)}</tr>" for row in grid) + "</table>"
    text = "\n".join(texts[at] for row in grid for at in row if at in texts)
    return html, text, sorted(index for found in held.values() for index in found), outside


def text_elements(number: int, chars: Sequence[Char], blocks: Sequence[Block]) -> list[dict[str, Any]]:
    """The text elements of a page in reading order, each with its `_lines` and the box of its characters (`_box`,
    in page points)."""
    shown: dict[int, list[int]] = {}
    loose: list[list[int]] = []  # runs of characters no block holds
    hidden: list[int] = []
    owned: set[int] = set()
    last = None
    for index, char in enumerate(chars):
        if char.box is None:
            continue
        owned.add(index)
        if char.hidden:
            hidden.append(index)
            last = None
            continue
        owner = _owner(char, blocks)
        if owner is not None:
            shown.setdefault(owner, []).append(index)
        elif last is None and loose and all(chars[i].box is None for i in range(loose[-1][-1] + 1, index)):
            loose[-1].append(index)
        else:
            loose.append([index])
        last = owner

    def element(indices: Sequence[int], category: str, **marks) -> dict[str, Any]:
        lines = _lines(chars, indices, owned)
        box = (min(line.left for line in lines), min(line.y - line.height for line in lines),
               max(line.right for line in lines), max(line.y for line in lines))
        return {"page": number, "category": category,
                "content": {"text": "\n".join(line.text for line in lines), "html": ""},
                "_origin": "pdf_text_layer", "_lines": lines, "_box": box, **marks}

    elements = []
    for index in sorted(shown):
        block = blocks[index]
        if _inside_picture(block, blocks):
            elements.append(element(shown[index], "paragraph", _no_flow=True))
            continue
        found = _table(chars, shown[index], block.cells, owned) if block.label == "table" else None
        if found:
            html, text, inside, outside = found
            table = element(inside, "table", _inferred_structure=True)
            table["content"] = {"text": text, "html": html}
            elements.append(table)
            if outside:  # in the table's box and in no cell of it
                loose.append(outside)
            continue
        category = _CATEGORIES.get(block.label, "paragraph")
        # neither the level nor whether it is a heading is something the file says
        marks = ({"_heading_explicit": False, "_heading_origin": "inferred"} if category.startswith("heading")
                 else {})
        elements.append(element(shown[index], category, **marks))
    for run in loose:
        place(elements, element(run, "paragraph", _no_flow=True))
    if hidden:
        elements.append(element(hidden, "paragraph", _ocr_layer=True))
    return elements


def place(elements: list[dict[str, Any]], item: dict[str, Any], box: tuple | None = None) -> None:
    """Put `item` (no block of the model's order) before the first text that begins below its top and shares its
    columns, else at the end."""
    left, top, right, _ = box or item["_box"]
    at = next((index for index, element in enumerate(elements)
               if "_box" in element and element["_box"][1] >= top
               and element["_box"][0] < right and left < element["_box"][2]), len(elements))
    elements.insert(at, item)
