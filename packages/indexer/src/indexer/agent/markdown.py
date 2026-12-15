"""The Markdown structure of an answer body (contract 9.1 `body`, 9.4, 9.5).

One reading and one removal for every path that touches a body: splitting it into claims (`citation_text`), building
the answer from the claims that passed (`answer.build_body`) and giving a stored answer again without what may not be
shown (`redaction`). The blocks are read by a CommonMark parser with GFM tables, as the screen renders them; a body is
never rebuilt from its parts, only cut, so what stays is written exactly as it was.
"""
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from markdown_it import MarkdownIt

_PARSER = MarkdownIt("commonmark").enable("table")
CITATION = re.compile(r'\[((?=[\d,\-\s]*\d)[\d,\-\s]+)\]')
_MARKUP_ONLY = re.compile(r'^[\s|:\-*#>`_=~+.]*$')
_LINE_MARKERS = re.compile(r"^(?:[ \t]*>)*[ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+(?:\[[ xX]\][ \t]+)?)?")
_DEFINITION = re.compile(r"^(?:[ \t]*>)*[ \t]*\[[^\]]+\]:")
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_LINK = re.compile(r'(!?)\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\(\s*<?([^()\s<>]*(?:\([^()\s]*\)[^()\s<>]*)*)>?'
                   r'(?:\s+(?:"[^"]*"|\'[^\']*\'))?\s*\)')
_DELIMITER = re.compile(r"^[ \t>]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$")
CODE_KINDS = frozenset({"code"})
TABLE_KINDS = frozenset({"header", "row", "rule"})


@dataclass(frozen=True)
class Block:
    """A leaf block: its lines (`first`..`last`, inclusive) and where the text of each starts on its line."""
    kind: str  # paragraph, heading, header, rule, row, code, html, hr
    first: int
    last: int
    starts: tuple[int, ...]
    level: int = 0  # heading level
    table: int = -1  # which table a header, rule or row belongs to
    content: str = ""  # a code block's code, its containers aside


@dataclass
class Layout:
    lines: list[tuple[int, int]]  # (start, end) of each line, the newline aside
    blocks: list[Block] = field(default_factory=list)
    items: list[tuple[int, int]] = field(default_factory=list)  # list items: first and last line
    quotes: list[tuple[int, int]] = field(default_factory=list)


def _lines(body: str) -> list[tuple[int, int]]:
    found, position = [], 0
    for line in body.split("\n"):
        found.append((position, position + len(line)))
        position += len(line) + 1
    return found


def layout(body: str) -> Layout:
    """`body` with `\\n` line ends (`normalize`)."""
    result = Layout(_lines(body))
    text = [body[start:end] for start, end in result.lines]
    tokens = _PARSER.parse(body)
    table = -1
    for index, token in enumerate(tokens):
        if token.map is None:
            continue
        first, last = token.map[0], min(token.map[1], len(text)) - 1
        while last > first and not text[last].strip():
            last -= 1
        marker = _LINE_MARKERS.match(text[first]).end()
        if token.type == "list_item_open":
            result.items.append((first, last))
        elif token.type == "blockquote_open":
            result.quotes.append((first, last))
        elif token.type == "table_open":
            table += 1
        elif token.type == "tr_open":
            header = not any(item.kind == "header" and item.table == table for item in result.blocks)
            result.blocks.append(Block("header" if header else "row", first, first, (marker,), table=table))
            if header:
                rule = _LINE_MARKERS.match(text[first + 1]).end()
                result.blocks.append(Block("rule", first + 1, first + 1, (rule,), table=table))
        elif token.type in ("paragraph_open", "heading_open"):
            content = tokens[index + 1].content.split("\n")
            if token.type == "heading_open" and token.markup.startswith("#"):
                after = text[first].find("#") + len(token.markup)
                found = text[first].find(content[0], after) if content[0] else len(text[first])
                result.blocks.append(Block("heading", first, first, (max(found, after),), level=len(token.markup)))
                continue
            setext = token.type == "heading_open"
            starts = []
            for offset, line in enumerate(content[:last - first + 1]):
                raw = text[first + offset].rstrip()
                start = len(raw) - len(line.strip()) if raw.endswith(line.strip()) else 0
                starts.append(max(start, _LINE_MARKERS.match(raw).end()))  # a task box is the item's marker
            result.blocks.append(Block("heading" if setext else "paragraph", first, last if setext else
                                       first + len(starts) - 1, tuple(starts),
                                       level=(1 if token.markup == "=" else 2) if setext else 0))
        elif token.type == "fence":
            result.blocks.append(Block("code", first, last, (max(text[first].find(token.markup), 0),),
                                       content=token.content))
        elif token.type in ("code_block", "html_block"):
            kind = "code" if token.type == "code_block" else "html"
            result.blocks.append(Block(kind, first, last, (0,), content=token.content))
        elif token.type == "hr":
            result.blocks.append(Block("hr", first, first, (marker,)))
    return result


def code_ranges(text: str) -> list[tuple[int, int]]:
    """Code blocks and code spans: what is written there is code, so a bracket in it is no citation."""
    if "`" not in text and "~~~" not in text and "    " not in text and "\t" not in text:
        return []
    shape = layout(text)
    found = [(shape.lines[block.first][0], shape.lines[block.last][1])
             for block in shape.blocks if block.kind in CODE_KINDS]
    for match in _CODE_SPAN.finditer(text):
        if not any(start <= match.start() < end for start, end in found):
            found.append(match.span())
    return found


def outside_code(text: str, pattern: re.Pattern) -> list[re.Match]:
    matches = list(pattern.finditer(text))
    if not matches:
        return []
    ranges = code_ranges(text)
    return [match for match in matches if not any(start <= match.start() < end for start, end in ranges)]


def substitute(text: str, pattern: re.Pattern, replace: Callable[[re.Match], str]) -> str:
    """`pattern.sub` outside code."""
    pieces, position = [], 0
    for match in outside_code(text, pattern):
        pieces += [text[position:match.start()], replace(match)]
        position = match.end()
    return "".join(pieces) + text[position:]


def visible(text: str) -> str:
    """The text of inline Markdown as the reader sees it: formatting is no part of a statement."""
    found = []
    for token in _PARSER.parseInline(text):
        for child in token.children or ():
            if child.type in ("softbreak", "hardbreak"):
                found.append(" ")
            elif child.type == "code_inline":  # still code: a bracket in it is no citation
                found.append(f"{child.markup}{child.content}{child.markup}")
            elif child.type in ("text", "text_special", "html_inline", "image"):
                found.append(child.content)
    return "".join(found)


def fenced(code: str) -> str:
    """`code` as a fenced block, so that it reads as code wherever it is quoted."""
    fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", code))])
    return f"{fence}\n{code.rstrip()}\n{fence}" if code.strip() else ""


def marks(body: str) -> list[tuple[int, str]]:
    """The citation markers of a body with their positions, code aside."""
    return [(match.start(), match.group(0)) for match in outside_code(body, CITATION)]


def normalize(text: str) -> str:
    """An answer model's text as the body it can be verified and shown as, without changing what it says:
    - an indented code block is written fenced: indented lines would become part of a list above them when the
      text between is left out;
    - a link is written as its text and its address, an image as its description: what the reader could follow is
      then text that is verified like the rest, and nothing is fetched or opened by showing the answer;
    - a table is set off by blank lines: with a text line right before or after it, parsers differ on where it
      starts and ends;
    - citations after the closing `|` of a table row (or in a cell beyond the header's) move into the last cell:
      the screen drops such a cell, and the citations with it."""
    text = _fence_indented(text.replace("\r\n", "\n").replace("\r", "\n"))
    text = _set_off_tables(substitute(text, _LINK, _plain_link))
    shape = layout(text)
    lines = text.split("\n")
    widths = {block.table: len(cells(lines[block.first][block.starts[0]:]))
              for block in shape.blocks if block.kind == "header"}
    for block in shape.blocks:
        if block.kind != "row":
            continue
        line = lines[block.first]
        head, row = line[:block.starts[0]], line[block.starts[0]:].rstrip()
        trailing = re.search(r"\|\s*((?:\[[\d,\-\s]+\]\s*)+)\|?$", row)
        if trailing is None or not CITATION.search(trailing.group(1)):
            continue
        before = row[:trailing.start()]
        if len(cells(before + "|")) != widths[block.table]:
            continue  # the citations fill the last column of the table: shown where they are
        lines[block.first] = f"{head}{before.rstrip()} {trailing.group(1).strip()} |"
    return "\n".join(lines)


def _fence_indented(text: str) -> str:
    if "    " not in text and "\t" not in text:
        return text
    lines = text.split("\n")
    for block in reversed(layout(text).blocks):
        if block.kind != "code" or lines[block.first].lstrip(" >\t").startswith(("```", "~~~")):
            continue
        code = block.content.rstrip("\n").split("\n")
        first = lines[block.first]
        outer = first[:len(first) - len(code[0].lstrip())] if code[0].strip() else first
        outer = outer[:len(outer) - len(code[0]) + len(code[0].lstrip())]
        outer = outer[:-4] if outer.endswith("    ") else outer.rstrip("\t")
        lines[block.first:block.last + 1] = [outer + line for line in fenced(block.content).split("\n")]
    return "\n".join(lines)


def _set_off_tables(text: str) -> str:
    if "|" not in text:
        return text
    lines = text.split("\n")
    code = code_ranges(text)
    positions = _lines(text)
    inside = [any(start <= line_start < end for start, end in code) for line_start, _ in positions]
    blank_before: set[int] = set()
    for index in range(1, len(lines)):
        header = lines[index - 1]
        if inside[index] or "|" not in lines[index] or "|" not in header or not _DELIMITER.match(lines[index]):
            continue
        blank_before.add(index - 1)
        after = index + 1
        while after < len(lines) and "|" in lines[after]:
            after += 1
        blank_before.add(after)
    result: list[str] = []
    for index, line in enumerate(lines):
        if index in blank_before and result and result[-1].strip(" >\t") and line.strip(" >\t"):
            result.append(re.match(r"^(?:[ \t]*>)*", line).group(0))  # inside a quote, the blank line stays in it
        result.append(line)
    return "\n".join(result)


def _plain_link(match: re.Match) -> str:
    image, label, address = match.group(1), match.group(2), match.group(3)
    if image:
        return label
    if re.fullmatch(r"[\d,\-\s]+", label):  # a citation followed by a parenthesis, not a link
        return f"[{label}] ({address})"
    return label if not address or address == label else f"{label} ({address})"


def cells(row: str) -> list[str]:
    bare = row.strip()
    bare = bare.removeprefix("|")
    bare = bare[:-1] if bare.endswith("|") and not bare.endswith("\\|") else bare
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", bare)]



def cut(body: str, spans: list[tuple[int, int]]) -> tuple[str, Callable[[int], int]]:
    """`body` without the spans and without what is left of the structure around them: an emptied line, list item,
    quote or table (its header goes with its last row), a definition nothing shows, doubled blank lines. Returns the
    new body and the map of a position of `body` into it."""
    shape = layout(body)
    gone = bytearray(len(body) + 1)

    def remove(start: int, end: int) -> None:
        end = min(end, len(body))
        gone[start:end] = b"\x01" * max(0, end - start)

    for start, end in spans:
        remove(start, end)
    block_of: dict[int, Block] = {}
    for block in shape.blocks:
        for line in range(block.first, block.last + 1):
            block_of[line] = block
    content = {block.first + offset: start for block in shape.blocks for offset, start in enumerate(block.starts)}

    def left(index: int) -> str:
        start, end = shape.lines[index]
        return "".join(body[at] for at in range(start + content.get(index, 0), end) if not gone[at])

    def emptied(index: int) -> bool:
        start, end = shape.lines[index]
        if not any(gone[start:end + 1]):
            return False
        block = block_of.get(index)
        rest = left(index)
        if block is not None and block.kind in CODE_KINDS:
            return not rest.strip()
        return bool(_MARKUP_ONLY.match(CITATION.sub("", rest)))

    dropped = {index for index in range(len(shape.lines)) if emptied(index)}
    dropped |= {index for index, (start, end) in enumerate(shape.lines)
                if index not in block_of and _DEFINITION.match(body[start:end])}
    for table in {block.table for block in shape.blocks if block.kind == "header"}:
        parts = [block for block in shape.blocks if block.table == table]
        if all(block.first in dropped for block in parts if block.kind == "row"):
            dropped |= {block.first for block in parts}
    for block in shape.blocks:  # a heading written over its underline
        if block.kind == "heading" and all(block.first + offset in dropped for offset in range(len(block.starts))):
            dropped |= set(range(block.first, block.last + 1))
    for first, last in [*shape.items, *shape.quotes]:
        inside = [index for index in range(first, last + 1) if index not in dropped]
        if all(_MARKUP_ONLY.match(left(index)) for index in inside) and len(inside) <= last - first:
            dropped |= set(range(first, last + 1))

    item_starts = {first for first, _ in shape.items}
    for first, last in sorted(shape.items, reverse=True):  # inner items first
        if first not in dropped:
            continue
        rest = [index for index in range(first + 1, last + 1) if index not in dropped and left(index).strip()]
        if not rest:
            continue
        follower = block_of.get(rest[0])
        if rest[0] not in item_starts and follower is not None and follower.kind == "paragraph":
            dropped.discard(first)  # the text that stays takes the item's marker
            remove(shape.lines[first][0] + content[first], shape.lines[rest[0]][0] + content[rest[0]])
            dropped |= set(range(first + 1, rest[0]))
            dropped.discard(rest[0])
            continue
        start, end = shape.lines[first]
        marker = _LINE_MARKERS.match(body[start:end]).group(0)
        indent = len(marker) - len(marker.lstrip(" \t>"))
        width = len(marker) - indent
        for index in range(first + 1, last + 1):
            line_start, line_end = shape.lines[index]
            spaces = len(body[line_start:line_end]) - len(body[line_start:line_end].lstrip(" "))
            remove(line_start, line_start + min(width, spaces))

    in_item = {index for first, last in shape.items for index in range(first, last + 1)}
    for index in sorted(dropped):
        start, end = shape.lines[index]
        block = block_of.get(index)
        neighbours = [other for other in (index - 1, index + 1)
                      if 0 <= other < len(shape.lines) and other not in dropped and left(other).strip()]
        separates = (len(neighbours) == 2 and index not in in_item
                     and (block is None or block.kind not in TABLE_KINDS)
                     and block_of.get(index - 1) is not block_of.get(index + 1))
        remove(start, end if separates else end + 1)

    for index, (start, end) in enumerate(shape.lines):  # spaces left beside a removed part of a line
        if index in dropped or not any(gone[start:end]):
            continue
        for at in range(start + 1, end):
            if gone[at - 1] and not gone[at] and body[at] in " \t":
                gone[at] = 1
        if gone[end - 1]:
            at = end - 1
            while at >= start + content.get(index, 0) and (gone[at] or body[at] in " \t"):
                gone[at] = 1
                at -= 1
    _tidy(body, shape, block_of, gone, remove)

    before = [0] * (len(body) + 1)
    for index in range(len(body)):
        before[index + 1] = before[index] + (0 if gone[index] else 1)
    return "".join(character for index, character in enumerate(body) if not gone[index]), before.__getitem__


def _tidy(body: str, shape: Layout, block_of: dict[int, Block], gone: bytearray,
          remove: Callable[[int, int], None]) -> None:
    """Rules at an edge or beside another, doubled blank lines and blank lines at the ends, code aside."""
    def alive(index: int) -> str | None:
        start, end = shape.lines[index]
        if start < len(body) and end < len(body) and gone[start:end + 1].count(1) == end + 1 - start:
            return None
        return "".join(body[at] for at in range(start, end) if not gone[at])

    rest = [(index, text) for index in range(len(shape.lines)) if (text := alive(index)) is not None]

    def is_rule(index: int) -> bool:
        return index in block_of and block_of[index].kind == "hr"

    said = [(index, text) for index, text in rest if text.strip()]
    for position, (index, _) in enumerate(said):
        if is_rule(index) and (position in (0, len(said) - 1) or is_rule(said[position - 1][0])):
            remove(shape.lines[index][0], shape.lines[index][1] + 1)
    rest = [(index, text) for index in range(len(shape.lines)) if (text := alive(index)) is not None]
    blank = True
    for index, text in rest:
        if text.strip() or (index in block_of and block_of[index].kind in CODE_KINDS):
            blank = False
            continue
        if blank:
            remove(shape.lines[index][0], shape.lines[index][1] + 1)
        blank = True
    end = len(body)
    while end and (gone[end - 1] or body[end - 1] in " \t\n"):
        gone[end - 1] = 1
        end -= 1
