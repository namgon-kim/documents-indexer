"""Whether a provided hit is the evidence a case names — two questions, kept apart.

A hit is an item of the saved output of the `search` tool (`tools.search.checked_output`): the element it points at
(`element_ref`) and where that element lies (`source_locations`). Only what the executor provided is compared, so a
document the requester cannot read, or content whose check did not pass, is never a hit.

`locates` — the element is where the case says ("the table was found"): the document and one of the element's
locations: the `page` or `slide`; the `sheet` whose range holds the evidence's `a1_range`; the HWP `section` (and
`paragraph`; the paragraph path counts from 0).

`evidence_matches` — the evidence is in it ("the evidence was found"): the evidence is one source range — its
location narrowed by `row`, `column` and `a1_range` — and `contains_line` must be found inside that range
(`content`: the source cells of a table whatever its storage, read with their headers; the lines of any other
element). Where and what are never judged apart: a cell of another page, or outside the A1 range, does not count.
An evidence that names no more than the place is met by the element being there.
"""
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol

from indexer.embedding_input import embedding_text
from indexer.evaluation.cases import Evidence, a1_bounds, has_cell


class Content(Protocol):
    """The source content in an evidence's range (`evaluation.content.ElementContent`)."""

    def readings(self, hit: Mapping[str, Any], expected: Evidence, locations: Sequence[Mapping[str, Any]]
                 ) -> Iterable[str]: ...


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
    if expected.sheet is None and expected.section is None:  # a range of a CSV/TSV file: its whole-file unit
        held = location.get("a1_range")
        return (location.get("unit_kind") == "whole_file" and not location.get("sheet_name") and bool(held)
                and _range_holds(held, expected.a1_range))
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


def _locations(expected: Evidence, hit: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if expected.document_id != hit["element_ref"]["document_id"]:
        return []
    return [location for location in hit.get("source_locations", ()) if _located(expected, location)]


def locates(expected: Evidence, hit: Mapping[str, Any]) -> bool:
    return bool(_locations(expected, hit))


def evidence_matches(expected: Evidence, hit: Mapping[str, Any], content: Content) -> bool:
    locations = _locations(expected, hit)
    if not locations:
        return False
    ranged = has_cell(expected) or expected.a1_range is not None
    if not ranged and not expected.contains_line:
        return True
    readings = content.readings(hit, expected, locations)
    if not expected.contains_line:
        return any(True for _ in readings)
    return any(matches_terms(expected.contains_line, reading) for reading in readings)
