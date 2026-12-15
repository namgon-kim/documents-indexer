"""Citation markers and claim units of answer text, ported from the PoC `citations` and `answer_audit`.

Kept rules: a bracket is a citation only when it holds digits (Markdown checkboxes stay text), ranges expand
(`[2-4]`), malformed numeric lists are not citations, at most 100 numbers per marker; unregistered citations in an
old display can be shown as `[근거 확인 불가]` (never a verification success, 9.3). A bracket in code is code.

Units follow the Markdown structure of the body (`markdown.layout`): a sentence of a paragraph, list item or quote,
a heading, a table row, a whole code block. The markers of the structure (list, quote and heading markers, table
rules) are outside every unit, so removing a unit is removing what it says.
"""
import re
from dataclasses import dataclass, replace

from indexer.agent import markdown
from indexer.agent.markdown import CITATION

MAX_CITATIONS = 100
UNVERIFIED = '[근거 확인 불가]'
SEPARATOR = re.compile(r'(?<=[.!?。])[ \t]+(?!\[)|(?<=\])[ \t]+(?=[가-힣A-Za-z*_`~])')
# What a sentence is not split inside: the two halves would each hold half of the formatting.
UNSPLIT = re.compile(r'(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)|\*\*(?=\S).+?(?<=\S)\*\*|__(?=\S).+?(?<=\S)__|'
                     r'~~(?=\S).+?(?<=\S)~~|(?<![*\w])\*(?=[^*\s]).+?(?<=[^*\s])\*(?!\*)')
FORMATTING = re.compile(r'^[\s|:\-*#>`_=~+.]*$')
def parse_citation(value: str) -> list[int] | None:
    numbers: list[int] = []
    for part in value.split(','):
        match = re.fullmatch(r'\s*(\d{1,6})(?:\s*-\s*(\d{1,6}))?\s*', part)
        if not match:
            return None
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) is not None else start
        if start < 1 or end < start or end - start + len(numbers) + 1 > MAX_CITATIONS:
            return None
        numbers.extend(range(start, end + 1))
    return list(dict.fromkeys(numbers))


def citation_numbers(text: str) -> list[int]:
    return [number for match in markdown.outside_code(text, CITATION)
            if (numbers := parse_citation(match.group(1))) is not None for number in numbers]


def has_malformed_citation(text: str) -> bool:
    return any(parse_citation(match.group(1)) is None for match in markdown.outside_code(text, CITATION))


def render_citations(text: str, limit: int) -> str:
    """Old display path only: numbers beyond the registered citations become `[근거 확인 불가]`."""
    def render(match):
        numbers = parse_citation(match.group(1))
        if numbers is None:
            return UNVERIFIED
        return ''.join(f'[{number}]' if number <= limit else UNVERIFIED for number in numbers)
    return markdown.substitute(text, CITATION, render)


def renumber(text: str, mapping: dict[int, int]) -> str:
    """Rewrite citation markers with new numbers; numbers without a mapping are dropped from the marker."""
    def replace_marker(match):
        numbers = parse_citation(match.group(1))
        if numbers is None:
            return match.group(0)
        kept = [mapping[number] for number in numbers if number in mapping]
        return ''.join(f'[{number}]' for number in dict.fromkeys(kept))
    return markdown.substitute(text, CITATION, replace_marker)


def strip_citations(text: str) -> str:
    return markdown.substitute(text, CITATION, lambda match: '')


def renumbered_span(body: str, start: int, end: int, mapping: dict[int, int]) -> tuple[str, int, int]:
    """The text of a span of `body` and where it is once the body's citations are renumbered. Read up to the span's
    ends, never the span alone: what is code is decided by what is before it."""
    head, through = renumber(body[:start], mapping), renumber(body[:end], mapping)
    return renumber(body, mapping)[len(head):len(through)], len(head), len(through)


@dataclass(frozen=True)
class Unit:
    start: int
    end: int
    text: str
    kind: str = "paragraph"  # the block it is of (`markdown.Block.kind`)
    header: tuple[str, ...] | None = None  # a Markdown table row: the column labels of its table
    level: int = 0  # heading level
    marks: str = ""  # its citation markers, as the whole body reads them (code aside)
    code: str = ""  # a code unit's code

    @property
    def is_header(self) -> bool:
        """A table header row: labels, read with each row below it."""
        return self.kind == "header"

    @property
    def formatting(self) -> bool:
        """Formatting only (table rules, separators, table header labels): may stay outside claims (9.4); a header's
        labels are verified through the rows that use them (`statement`)."""
        return self.kind in ("header", "rule") or bool(FORMATTING.match(strip_citations(self.statement)))

    @property
    def statement(self) -> str:
        """The claim the unit makes, as the reader sees it: a table row read with its column labels
        (`label: cell, …`), a code block as its code, else its text without the Markdown formatting."""
        if self.kind == "code":
            code = markdown.fenced(self.code)
            return f"{code}\n{self.marks}".rstrip() if code else ""
        if self.kind == "row" and self.header:
            cells = [markdown.visible(cell) for cell in markdown.cells(strip_citations(self.text))]
            cells += [""] * (len(self.header) - len(cells))
            pairs = [f"{label}: {cell}" for label, cell in zip(self.header, cells, strict=False)]
            return ", ".join(pairs + cells[len(self.header):]) + (f" {self.marks}" if self.marks else "")
        if self.kind == "rule":
            return self.text
        return markdown.visible(self.text)


def _sentences(text: str) -> list[tuple[int, int]]:
    whole = [match.span() for match in UNSPLIT.finditer(text)]
    found, position = [], 0
    for match in SEPARATOR.finditer(text):
        if any(start < match.start() < end for start, end in whole):
            continue
        found.append((position, match.start()))
        position = match.end()
    found.append((position, len(text)))
    return [(start, end) for start, end in found if text[start:end].strip()]


def split_units(body: str) -> list[Unit]:
    """The units of a body with `\n` line ends (`markdown.normalize`)."""
    shape = markdown.layout(body)
    cited = markdown.marks(body)
    units: list[Unit] = []
    labels: dict[int, tuple[str, ...]] = {}

    def add(start: int, end: int, kind: str, **fields) -> None:
        raw = body[start:end]
        start, end = start + len(raw) - len(raw.lstrip()) if kind != "code" else start, start + len(raw.rstrip())
        if start >= end:
            return
        # Citations standing alone after a sentence, a heading or a code block are its citations.
        if kind == "paragraph" and units and not strip_citations(body[start:end]).strip() \
                and units[-1].kind not in ("header", "rule", "row") \
                and not body[units[-1].end:start].strip(" \t\n>"):
            last = units[-1]
            units[-1] = replace(last, end=end, text=body[last.start:end])
            return
        units.append(Unit(start, end, body[start:end], kind, **fields))

    for block in shape.blocks:
        first, last = shape.lines[block.first][0], shape.lines[block.last][1]
        if block.kind in ("code", "html"):
            add(first + block.starts[0], last, block.kind, code=block.content if block.kind == "code" else "")
        elif block.kind == "header":
            labels[block.table] = tuple(markdown.visible(strip_citations(cell)).strip()
                                        for cell in markdown.cells(body[first + block.starts[0]:last]))
            add(first + block.starts[0], last, "header")
        elif block.kind == "row":
            add(first + block.starts[0], last, "row", header=labels.get(block.table))
        elif block.kind == "rule":
            add(first + block.starts[0], last, "rule")
        elif block.kind in ("paragraph", "heading"):
            for offset, start in enumerate(block.starts):
                line_start, line_end = shape.lines[block.first + offset]
                text = body[line_start + start:line_end]
                if block.kind == "heading":
                    text = re.sub(r"[ \t]+#+[ \t]*$", "", text)
                    add(line_start + start, line_start + start + len(text), "heading", level=block.level)
                    continue
                for begin, end in _sentences(text):
                    add(line_start + start + begin, line_start + start + end, "paragraph")
    return [replace(unit, marks="".join(mark for at, mark in cited if unit.start <= at < unit.end))
            for unit in units]


def orphaned_headings(body: str, removed: list[tuple[int, int]]) -> list[Unit]:
    """The headings that title only removed content: what was written under them (up to the next heading of their
    level) is all in `removed`."""
    units = split_units(body)

    def is_removed(unit: Unit) -> bool:
        return any(unit.start < end and start < unit.end for start, end in removed)

    found = []
    for index, unit in enumerate(units):
        if unit.kind != "heading" or is_removed(unit):
            continue
        under = []
        for other in units[index + 1:]:
            if other.kind == "heading" and other.level <= unit.level:
                break
            if other.kind != "heading" and not other.formatting:
                under.append(other)
        if under and all(is_removed(other) for other in under):
            found.append(unit)
    return found
