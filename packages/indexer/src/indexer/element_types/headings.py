"""Section hierarchy from parser headings (the section bundle's document-level input, contract 2.6).

Taken from the PoC `heading_hierarchy` (`heading_marker`, `apply_flat_hierarchy`, `promote_chapter_headers`) and
the heading stack of `chunking.normalize_elements`, unchanged in behavior. The parser's heading classification
is kept; levels inferred from markers are marked `inferred` and never presented as source structure.

Items are dicts with `kind` (`heading` for headings), `text`, `key` (unique per item), optional
`heading_level`, `heading_level_explicit`, `parser_label`, `page` and `top`/`bottom` (normalized y of the
block). `resolve_hierarchy` sets `heading_level`, `heading_level_origin` on headings and `heading_path` /
`heading_keys` (the enclosing headings, a heading included in its own path) on every item.
"""
import re
from dataclasses import dataclass

# A bounded Roman grammar prevents words such as LLM or IDC being treated as numerals.
_ROMAN = r"(?:XII|XI|IX|VIII|VII|VI|IV|III|II|I|X|V|Ⅻ|Ⅺ|Ⅹ|Ⅸ|Ⅷ|Ⅶ|Ⅵ|Ⅴ|Ⅳ|Ⅲ|Ⅱ|Ⅰ)"
_ROMAN_HEADING = re.compile(rf"^\s*{_ROMAN}(?:[.)]\s*|\s+)\S")
_CHAPTER_HEADING = re.compile(r"^\s*제\s*\d+\s*[장편부](?:\s|[.)]|$)")
_YEAR_TITLE = re.compile(r"^\s*(?:19|20)\d{2}\s+\S")
_NUMBERED = re.compile(r"^\s*(\d{1,3}(?:\.\d{1,3})*)(?:\.(?=\s|$)|(?=\s|$))")
_HYPHEN_NUMBERED = re.compile(r"^\s*(\d{1,3}(?:-\d{1,3})+)(?:[.)](?=\s|$)|(?=\s|$))")
_SUBITEM = re.compile(r"^\s*(?:(\d+)\)|([가-힣])\.)(?:\s|$)")
# Number labels as written in the source (contract 2.5.1 `number_label`, e.g. `1-1-1`, `제12조`, `가.`).
_LABEL = re.compile(
    rf"^\s*(제\s*\d+\s*[장편부절관조항](?:의\s*\d+)?|{_ROMAN}[.)]?|\d{{1,3}}(?:-\d{{1,3}})+[.)]?"
    r"|\d{1,3}(?:\.\d{1,3})*\.?|\d+\)|[가-힣]\.)(?=\s|$)")
PAGE_TOP = 0.12
PAGE_TOP_LIMIT = 0.2
FURNITURE = {"header", "page_header", "page_number"}


@dataclass(frozen=True)
class HeadingMarker:
    kind: str
    key: str | None = None


def heading_marker(text: str, *, is_first: bool = False, parser_label: str | None = None,
                   hyphen_keys=()) -> HeadingMarker:
    """Classify only structural markers; unmatched text remains ambiguous."""
    if parser_label == "doc_title":
        return HeadingMarker("root")
    if _CHAPTER_HEADING.match(text) or _ROMAN_HEADING.match(text):
        return HeadingMarker("root")
    if is_first and _YEAR_TITLE.match(text):
        return HeadingMarker("root")
    if match := _SUBITEM.match(text):
        return HeadingMarker("subitem", "number" if match.group(1) else "korean")
    if (match := _HYPHEN_NUMBERED.match(text)) and match.group(1) in hyphen_keys:
        return HeadingMarker("number", match.group(1).replace("-", "."))
    if match := _NUMBERED.match(text):
        return HeadingMarker("number", match.group(1))
    return HeadingMarker("ambiguous")


def number_label(title: str) -> str | None:
    match = _LABEL.match(title)
    return re.sub(r"\s+", "", match.group(1)) if match else None


def _hyphen_keys(items) -> set[str]:
    numbers = {match.group(1) for item in items if item.get("kind") == "heading"
               if (match := _HYPHEN_NUMBERED.match(item.get("text", "")))}
    keys = set()
    for number in numbers:
        parent = number.rpartition("-")[0]
        # A sibling sequence is evidence at any depth; year-like prefixes are not numbering.
        if int(number.split("-")[0]) < 1000 and (parent in numbers or any(
                other != number and other.rpartition("-")[0] == parent for other in numbers)):
            keys.add(number)
            if parent in numbers:
                keys.add(parent)
    return keys


def apply_flat_hierarchy(items, *, preserve_explicit: bool = False) -> None:
    """Infer levels from explicit markers while keeping ambiguous labels local.

    The stack holds (level, text, key, numeric key, marker). A later numbered sibling discards ambiguous
    descendants and resumes from its numbered parent.
    """
    stack: list[tuple] = []
    hyphen_keys = _hyphen_keys(items)
    first_heading = True
    for item in items:
        if item["kind"] == "heading":
            marker = heading_marker(item["text"], is_first=first_heading, parser_label=item.get("parser_label"),
                                    hyphen_keys=hyphen_keys)
            first_heading = False
            level = item.get("heading_level", 1)
            number_key = marker.key if marker.kind == "number" else None
            fixed = preserve_explicit and (level > 1 or item.get("heading_level_explicit"))
            if fixed:
                pass
            elif marker.kind == "root":
                level = 1
            elif marker.kind == "subitem" and stack:
                sibling = next((entry for entry in reversed(stack) if entry[4] == marker), None)
                level = sibling[0] if sibling else min(6, stack[-1][0] + 1)
            elif marker.kind == "number":
                parent_key = number_key.rpartition(".")[0]
                parent = (next((entry for entry in reversed(stack) if entry[3] == parent_key), None)
                          if parent_key else None)
                if parent:
                    level = min(6, parent[0] + 1)
                elif stack and stack[0][4].kind == "root":
                    level = 2
            elif marker.kind == "ambiguous" and stack and (
                    any(entry[3] for entry in stack) or stack[0][4].kind == "root"):
                level = min(6, stack[-1][0] + 1)
            if level != item.get("heading_level", 1):
                item["heading_level"], item["heading_level_origin"] = level, "inferred"
            stack = [entry for entry in stack if entry[0] < level]
            if item["text"]:
                stack.append((level, item["text"], item["key"], number_key, marker))
        item["heading_path"] = [entry[1] for entry in stack]
        item["heading_keys"] = [entry[2] for entry in stack]


def promote_chapter_headers(items) -> bool:
    """Promote unique top-of-page chapter markers followed by a heading (page headers in PDFs)."""
    pages: dict[int, list] = {}
    header_pages: dict[str, set] = {}
    for item in items:
        if page := item.get("page"):
            pages.setdefault(page, []).append(item)
            if item["kind"] in {"header", "page_header"}:
                header_pages.setdefault(item["text"].strip().casefold(), set()).add(page)
    promoted = False
    for page_items in pages.values():
        for index, item in enumerate(page_items):
            if item["kind"] not in {"header", "page_header"}:
                continue
            if len(header_pages.get(item["text"].strip().casefold(), ())) != 1:
                continue
            if heading_marker(item["text"]).kind != "root":
                continue
            top, bottom = item.get("top"), item.get("bottom")
            if top is None or bottom is None or top > PAGE_TOP or bottom > PAGE_TOP_LIMIT:
                continue
            if any(other["kind"] not in FURNITURE for other in page_items[:index]):
                continue
            following = next((other for other in page_items[index + 1:]
                              if other["kind"] not in FURNITURE), None)
            if not following or following["kind"] != "heading":
                continue
            item.update(kind="heading", heading_level=1, heading_level_origin="inferred", original_kind=item["kind"])
            promoted = True
    return promoted


def _stack_paths(items) -> None:
    stack: list[tuple[int, str, str]] = []
    for item in items:
        if item["kind"] == "heading":
            level = item.get("heading_level", 1)
            stack = [entry for entry in stack if entry[0] < level]
            if item["text"]:
                stack.append((level, item["text"], item["key"]))
        item["heading_path"] = [entry[1] for entry in stack]
        item["heading_keys"] = [entry[2] for entry in stack]


def resolve_hierarchy(items, *, page_headers_may_be_chapters: bool = False) -> None:
    """Explicit multi-level parser headings are kept; flat headings get conservative marker-based levels."""
    promoted = promote_chapter_headers(items) if page_headers_may_be_chapters else False
    for item in items:
        if item["kind"] == "heading":
            item.setdefault("heading_level", 1)
            item.setdefault("heading_level_origin", "parser")
    headings = [item for item in items if item["kind"] == "heading"]
    if not any(item["heading_level"] > 1 or item.get("heading_level_explicit") for item in headings):
        apply_flat_hierarchy(items)
    elif promoted:
        apply_flat_hierarchy(items, preserve_explicit=True)
    else:
        _stack_paths(items)
