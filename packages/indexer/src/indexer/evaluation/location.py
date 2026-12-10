"""Whether a provided hit is the evidence a case names.

A hit is an item of the saved output of the `search` tool (`tools.search.checked_output`): the element it points at
(`element_ref`), where that element lies (`source_locations`, contract 2.x) and its checked excerpt. Only what the
executor provided is compared, so a document the requester cannot read, or content whose check did not pass, is
never a hit — and so never counted.

Where (all numbers of the case are from 1; the document model counts from 0):
- `page`, `slide`: a location of the element carries that page or slide;
- `sheet` (+ `a1_range`): a location is on that sheet and its range holds the evidence's cell or range — a hit of
  a larger table or block holds the cells inside it; a location without a range holds none;
- `section` (+ `paragraph`): the element's HWP paragraph path (`[section, paragraph]`, from 0) is that section
  (and paragraph).

What (an element that lies there is not enough once the case says more):
- `row` / `column`: the element is a table that has a cell starting at that position (table coordinates, the
  cells layer's `_row`, `col`), and `contains_line` is found in that cell's text;
- `contains_line` alone: one line of the checked excerpt holds every listed text.

A table spanning pages is one element with a location per page: a cell is attributed to any page of its table,
the document model does not say which page a cell lies on.
"""
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from indexer.embedding_input import embedding_text
from indexer.evaluation.cases import Evidence, a1_bounds, has_cell

# the cells of a table element starting at a position: {(row, col): text}, table coordinates from 0; `None`
# stands for "any" (all rows of a column, all columns of a row)
CellReader = Callable[[Mapping[str, Any], int | None, int | None], Mapping[tuple[int, int], str]]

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


def evidence_matches(expected: Evidence, hit: Mapping[str, Any], cells: CellReader) -> bool:
    if expected.document_id != hit["element_ref"]["document_id"]:
        return False
    if not any(_located(expected, location) for location in hit.get("source_locations", ())):
        return False
    if has_cell(expected):
        row = None if expected.row is None else expected.row - 1
        column = None if expected.column is None else expected.column - 1
        return any(matches_terms(expected.contains_line, text) for text in cells(hit, row, column).values())
    if not expected.contains_line:
        return True
    return any(matches_terms(expected.contains_line, line) for line in (hit.get("excerpt") or "").splitlines())
