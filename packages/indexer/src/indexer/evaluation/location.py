"""Whether a provided hit is the evidence a case names — two questions, kept apart.

A hit is an item of the saved output of the `search` tool (`tools.search.checked_output`): the element it points at
(`element_ref`), where that element lies (`source_locations`) and its excerpt. Only what the executor provided is
compared, so a document the requester cannot read, or content whose check did not pass, is never a hit.

`locates` — the element is where the case says (a document and a place; "the table was found"):
- `page`, `slide`: a location of the element carries that page or slide;
- `sheet` (+ `a1_range`): a location is on that sheet and its range holds the evidence's cell or range; a location
  without a range holds none;
- `section` (+ `paragraph`): the element's HWP paragraph path (`[section, paragraph]`, from 0) is that section
  (and paragraph);
- with a `row`, only the locations of the table's fragment that holds that row count (`Content.units`): a cell
  of the second page's rows is not on the first page.

`evidence_matches` — the element holds the evidence ("the evidence was found"), judged on the element's checked
content and nothing else (`content`: the hit's excerpt is a view of it, not the basis):
- `row` / `column`: the table has a cell starting there (table coordinates; the case counts from 1) whose reading
  — the cell with its column and row headers — holds every `contains_line` text;
- `contains_line` alone: one line of the checked text holds every listed text;
- nothing more: the element being there is the evidence.
"""
import re
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from indexer.embedding_input import embedding_text
from indexer.evaluation.cases import Evidence, a1_bounds, has_cell


class Content(Protocol):
    """The checked content of a hit's element (`evaluation.content.ElementContent`)."""

    def lines(self, hit: Mapping[str, Any]) -> Sequence[str]: ...

    def cell_readings(self, hit: Mapping[str, Any], row: int | None, column: int | None) -> Sequence[str]: ...

    def units(self, hit: Mapping[str, Any], row: int | None) -> set[str] | None: ...

_NUMBER = re.compile(r"[+-]?\d+(?:[.,]\d+)*")


def matches_terms(terms: Sequence[str], text: str) -> bool:
    """Every term is in `text` (both as the embedding input sees them). A number is a whole number: `15` is not
    in `115` or `15.25`."""
    folded = embedding_text(text)
    for term in terms:
        term = embedding_text(term)
        if _NUMBER.fullmatch(term):
            if not re.search(r"(?<![\d.,+\-])" + re.escape(term) + r"(?![\d.,])", folded):
                return False
        elif term not in folded:
            return False
    return True


def _range_holds(outer: str, inner: str) -> bool:
    first_col, first_row, last_col, last_row = a1_bounds(outer)
    col, row, end_col, end_row = a1_bounds(inner)
    return first_col <= col and end_col <= last_col and first_row <= row and end_row <= last_row


def _located(expected: Evidence, location: Mapping[str, Any]) -> bool:
    if expected.page is not None:
        return location.get("page_number") == expected.page
    if expected.slide is not None:
        return location.get("slide_number") == expected.slide
    if expected.sheet is not None:
        if location.get("sheet_name") != expected.sheet:
            return False
        if expected.a1_range is None:
            return True
        held = location.get("a1_range")
        return bool(held) and _range_holds(held, expected.a1_range)
    path = location.get("paragraph_path")
    if not path or len(path) != 2 or path[0] + 1 != expected.section:
        return False
    return expected.paragraph is None or path[1] + 1 == expected.paragraph


def locates(expected: Evidence, hit: Mapping[str, Any], content: Content) -> bool:
    if expected.document_id != hit["element_ref"]["document_id"]:
        return False
    units = content.units(hit, None if expected.row is None else expected.row - 1)
    return any(_located(expected, location) for location in hit.get("source_locations", ())
               if units is None or location.get("source_unit_id") in units)


def evidence_matches(expected: Evidence, hit: Mapping[str, Any], content: Content) -> bool:
    if not locates(expected, hit, content):
        return False
    if has_cell(expected):
        row = None if expected.row is None else expected.row - 1
        column = None if expected.column is None else expected.column - 1
        return any(matches_terms(expected.contains_line, reading) for reading in content.cell_readings(hit, row, column))
    if not expected.contains_line:
        return True
    return any(matches_terms(expected.contains_line, line) for line in content.lines(hit))
