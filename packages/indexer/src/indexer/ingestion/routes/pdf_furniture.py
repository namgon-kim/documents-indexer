"""The headers, footers and page numbers the layout model took for body text (contract 3.6). One is named only where
all three hold: it runs from page to page (`refinedoc`), it stands in the margin the document itself shows, and a page
with the same line has it at the same height. The margin is the strip at the top or the bottom that the body text of no
page reaches. A line that is a page number and nothing else is named one; a line with no digit, written the same on
another page, a header or a footer. Every other line stays what the model says it is: `refinedoc` calls lines alike when
they are only similar, with their numbers blanked."""
import re
from collections.abc import Mapping, Sequence
from typing import Any

from refinedoc.enumeration import TargetedPart
from refinedoc.refined_document import RefinedDocument

_ROMAN = r"(?=[ivxlc])(?:c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
_EDGE = r"[-–—\s()\[\]./|·]*"
_PAGE_NUMBER = re.compile(rf"{_EDGE}(?:(?:page|p)\.?\s*)?(?:\d+|{_ROMAN})(?:\s*(?:/|of)\s*\d+)?"
                          rf"(?:\s*(?:쪽|페이지))?{_EDGE}", re.IGNORECASE)


def _running(pages: Sequence[Sequence[str]]) -> list[tuple[set[str], set[str]]]:
    """The running lines at the top and at the bottom of each page, each looked for in the pages as they are.
    `refinedoc`'s own call takes the headers out before it looks for footers, and fails on the pages that leaves
    empty."""
    found = []
    for part in (TargetedPart.HEADER, TargetedPart.FOOTER):
        document = RefinedDocument([list(lines) for lines in pages])
        document._separate_header_footer(part)  # refinedoc 1.0.1 (pinned): one of the two passes
        lines = document._processed_headers if part == TargetedPart.HEADER else document._processed_footers
        found.append([{line.strip() for line in detected} for detected in lines])
    return list(zip(*found, strict=True))


_HEADER, _FOOTER, _NUMBER = "page_header", "page_footer", "page_number"


def _from_edge(element: Mapping[str, Any], role: str, height: float) -> tuple[float, float]:
    """How near the text comes to its edge of the page and how far from it it reaches, in points from that edge."""
    lines = element["_lines"]
    top, bottom = min(line.y - line.height for line in lines), max(line.y for line in lines)
    return (top, bottom) if role == _HEADER else (height - bottom, height - top)


def _in_margin(candidates: list[tuple], body: Sequence[tuple[int, Mapping[str, Any]]],
               heights: Mapping[int, float]) -> list[tuple]:
    """The candidates that stand in the margin. A candidate that does not is body text, which may narrow the margin for
    the others, so they are judged again until none changes."""
    while True:
        chosen = {id(element) for _, element, *_ in candidates}
        text = [(number, element) for number, element in body if id(element) not in chosen]
        if not text:
            return []  # nothing shows where the body is, so nothing shows the margin
        kept = []
        for candidate in candidates:
            number, element, role, _ = candidate
            clear = min(_from_edge(other, role, heights[at])[0] for at, other in text)
            if _from_edge(element, role, heights[number])[1] <= clear:
                kept.append(candidate)
        if len(kept) == len(candidates):
            return kept
        candidates = kept


def mark_furniture(pages: Mapping[int, Sequence[dict[str, Any]]], heights: Mapping[int, float]) -> None:
    """`pages`: {page: its text elements, each with its `_lines`}; `heights`: {page: its height as shown, in
    points}."""
    shown = {number: sorted((element for element in elements if not element.get("_ocr_layer")),
                            key=lambda element: element["_lines"][0].y) for number, elements in sorted(pages.items())}
    numbers = [number for number, elements in shown.items() if elements]  # a page with no text has no line to compare
    if len(numbers) < 2:
        return
    found = _running([[line.text for element in shown[number] for line in element["_lines"]] for number in numbers])
    candidates = []  # (page, element, header or footer, what must be the same on another page)
    for number, (top, bottom) in zip(numbers, found, strict=True):
        for element, running, role in ((shown[number][0], top, _HEADER), (shown[number][-1], bottom, _FOOTER)):
            text = element["content"]["text"].strip()
            if element["category"] != "paragraph" or "\n" in text:
                continue
            if text in top | bottom and _PAGE_NUMBER.fullmatch(text):
                candidates.append((number, element, role, _NUMBER))  # its digits change from page to page
            elif text in running and not any(char.isdigit() for char in text):
                candidates.append((number, element, role, text))
    body = [(number, element) for number in numbers for element in shown[number]
            if element["category"] not in (_HEADER, _FOOTER, _NUMBER)]
    found_in_margin = _in_margin(candidates, body, heights)
    for number, element, role, key in found_in_margin:
        at = _from_edge(element, role, heights[number])[0]
        line = element["_lines"][0].height
        if any(other != number and (role, key) == (their_role, their_key)
               and abs(_from_edge(match, role, heights[other])[0] - at) < line
               for other, match, their_role, their_key in found_in_margin):
            element["category"] = _NUMBER if key == _NUMBER else role
