"""Citation markers and claim units of answer text, ported from the PoC `citations` and `answer_audit`.

Kept rules: a bracket is a citation only when it holds digits (Markdown checkboxes stay text), ranges expand
(`[2-4]`), malformed numeric lists are not citations, at most 100 numbers per marker; unregistered citations in an
old display can be shown as `[근거 확인 불가]` (never a verification success, 9.3).

The units of a body follow its Markdown structure (`markdown.parse`): a sentence of a paragraph, list item or quote,
a heading, a table row, a whole code block. The markers of the structure are outside every unit.
"""
import re
from dataclasses import dataclass

from indexer.agent import markdown
from indexer.agent.markdown import CITATION

MAX_CITATIONS = 100
UNVERIFIED = '[근거 확인 불가]'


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
    """The numbers of the markers written in `text` (of a body: its units' `marks`, which leave code aside)."""
    return [number for match in CITATION.finditer(text)
            if (numbers := parse_citation(match.group(1))) is not None for number in numbers]


def has_malformed_citation(text: str) -> bool:
    return any(parse_citation(match.group(1)) is None for match in CITATION.finditer(text))


def render_citations(text: str, limit: int) -> str:
    """Old display path only: numbers beyond the registered citations become `[근거 확인 불가]`."""
    def render(match):
        numbers = parse_citation(match.group(1))
        if numbers is None:
            return UNVERIFIED
        return ''.join(f'[{number}]' if number <= limit else UNVERIFIED for number in numbers)
    return CITATION.sub(render, text)


def strip_citations(text: str) -> str:
    return CITATION.sub('', text)


@dataclass(frozen=True)
class Unit:
    index: int  # in its document (`markdown.Document.units`)
    start: int
    end: int
    text: str
    kind: str  # paragraph, heading, header, rule, row, code
    claim: str  # what it says, its citation markers aside
    marks: str  # its citation markers
    header: tuple[str, ...] | None = None  # a table row: the column labels of its table
    level: int = 0  # heading level
    key: str = ""  # what makes two claims the same question for the model (`markdown.Unit.key`)
    code: str = ""  # a code unit's code, as written
    code_spans: tuple[str, ...] = ()  # the code spans written in it

    @property
    def is_header(self) -> bool:
        """A table header row: labels, read with each row below it."""
        return self.kind == "header"

    @property
    def formatting(self) -> bool:
        """No claim of its own (table rules, header labels, punctuation): may stay outside claims (9.4); a header's
        labels are verified through the rows that use them (`statement`)."""
        return self.kind in ("header", "rule") or markdown.is_markup_only(self.claim)

    @property
    def statement(self) -> str:
        """The claim the unit makes as the reader sees it, with its markers."""
        if not self.marks or self.kind == "rule":
            return self.claim
        return f"{self.claim}{chr(10) if self.kind == 'code' else ' '}{self.marks}"


def split_units(body: str) -> list[Unit]:
    """The units of a body as the writer writes it (`markdown.normalize`), where they are in it."""
    document = markdown.parse(body)
    written, spans = document.write()
    return units_of(document, written, spans)


def units_of(document: markdown.Document, body: str, spans: dict[int, tuple[int, int]]) -> list[Unit]:
    """The units of `document` that are in `body` at `spans`."""
    units = []
    for unit in document.units:
        if unit.index not in spans:
            continue
        start, end = spans[unit.index]
        units.append(Unit(unit.index, start, end, body[start:end], unit.kind,
                          unit.claim if unit.kind != "rule" else body[start:end], unit.marks, unit.header,
                          unit.level, unit.key, unit.code, tuple(unit.code_spans)))
    return units


def orphaned_headings(units: list[Unit], claimed: set[int], removed: set[int]) -> set[int]:
    """The headings that title only removed content: the claims written under them (up to the next heading of their
    level), subheadings included, are all `removed`. `claimed`: the units that are claims; what is none (the
    questions appended to an answer) is no content of a section."""
    gone = set(removed)
    found: set[int] = set()
    for position in range(len(units) - 1, -1, -1):  # the deepest and last first: a subheading may be left over nothing
        unit = units[position]
        if unit.kind != "heading" or unit.index in gone:
            continue
        under = []
        for other in units[position + 1:]:
            if other.kind == "heading" and other.level <= unit.level:
                break
            if other.index in claimed:
                under.append(other.index)
        if under and gone.issuperset(under):
            found.add(unit.index)
            gone.add(unit.index)
    return found
