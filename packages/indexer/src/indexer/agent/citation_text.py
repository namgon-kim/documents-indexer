"""Citation markers and sentence units of answer text, ported from the PoC `citations` and `answer_audit`.

Kept rules: a bracket is a citation only when it holds digits (Markdown checkboxes stay text), ranges expand
(`[2-4]`), malformed numeric lists are not citations, at most 100 numbers per marker; unregistered citations in an
old display can be shown as `[근거 확인 불가]` (never a verification success, 9.3). Answer units split at line
breaks, at sentence ends not followed by a citation, and after a citation followed by a new sentence.
"""
import re
from dataclasses import dataclass, replace

CITATION = re.compile(r'\[((?=[\d,\-\s]*\d)[\d,\-\s]+)\]')
MAX_CITATIONS = 100
UNVERIFIED = '[근거 확인 불가]'
SEPARATOR = re.compile(r'\n+|(?<=[.!?。])[ \t]+(?!\[)|(?<=\])[ \t]+(?=[가-힣A-Za-z])')
FORMATTING = re.compile(r'^[\s|:\-*#>`_=~+]*$')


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
    return [number for match in CITATION.finditer(text) if (numbers := parse_citation(match.group(1))) is not None
            for number in numbers]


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


def renumber(text: str, mapping: dict[int, int]) -> str:
    """Rewrite citation markers with new numbers; numbers without a mapping are dropped from the marker."""
    def replace(match):
        numbers = parse_citation(match.group(1))
        if numbers is None:
            return match.group(0)
        kept = [mapping[number] for number in numbers if number in mapping]
        return ''.join(f'[{number}]' for number in dict.fromkeys(kept))
    return CITATION.sub(replace, text)


def strip_citations(text: str) -> str:
    return CITATION.sub('', text)


@dataclass(frozen=True)
class Unit:
    start: int
    end: int
    text: str
    separator: str  # the text after the unit up to the next unit (whitespace or line breaks)
    header: tuple[str, ...] | None = None  # a Markdown table row: the column labels of its table
    is_header: bool = False  # a Markdown table header row: labels, read with each row below it

    @property
    def formatting(self) -> bool:
        """Formatting only (table rules, list markers, separators, table header labels): may stay outside claims
        (9.4); a header's labels are verified through the rows that use them (`statement`)."""
        return self.is_header or bool(FORMATTING.match(strip_citations(self.text)))

    @property
    def statement(self) -> str:
        """The claim the unit makes: a table row read with its column labels (`label: cell, …`), else its text."""
        if not self.header:
            return self.text
        cells = _cells(strip_citations(self.text))
        if len(cells) != len(self.header):
            return self.text
        marks = "".join(match.group(0) for match in CITATION.finditer(self.text))
        return ", ".join(f"{label}: {cell}" for label, cell in zip(self.header, cells, strict=True)) + (
            f" {marks}" if marks else "")


def split_units(body: str) -> list[Unit]:
    units: list[Unit] = []
    position = 0
    pieces = []
    for match in SEPARATOR.finditer(body):
        pieces.append((position, match.start(), body[match.start():match.end()]))
        position = match.end()
    pieces.append((position, len(body), ""))
    for start, end, separator in pieces:
        raw = body[start:end]
        stripped = raw.strip()
        if not stripped:
            if units:
                last = units[-1]
                units[-1] = Unit(last.start, last.end, last.text, last.separator + raw + separator)
            continue
        offset = start + (len(raw) - len(raw.lstrip()))
        trailing = raw[len(raw.rstrip()):]
        units.append(Unit(offset, offset + len(stripped), stripped, trailing + separator))
    return _tables(units)


def _row(text: str) -> bool:
    bare = strip_citations(text).strip()
    return bare.startswith("|") and bare.endswith("|") and len(bare) > 1


def _cells(text: str) -> list[str]:
    return [cell.strip() for cell in text.strip().strip("|").split("|")]


def _tables(units: list[Unit]) -> list[Unit]:
    """Markdown tables: a row followed by a `|---|` rule is the header; the rows after the rule carry its labels."""
    result = list(units)
    labels: tuple[str, ...] | None = None
    for index, unit in enumerate(result):
        rule = index + 1 < len(result) and _row(result[index + 1].text) and "-" in result[index + 1].text \
            and bool(FORMATTING.match(result[index + 1].text))
        if _row(unit.text) and rule:
            labels = tuple(strip_citations(cell).strip() for cell in _cells(unit.text))
            result[index] = replace(unit, is_header=True)
        elif _row(unit.text) and labels is not None and not unit.formatting:
            result[index] = replace(unit, header=labels)
        elif not _row(unit.text):
            labels = None
    return result
