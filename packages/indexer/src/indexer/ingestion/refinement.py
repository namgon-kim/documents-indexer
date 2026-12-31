"""Unresolved items of a reading and how answers about them are applied (contract 3.16). No model is called here
(`workers.refine` asks).

An item is made from what the reading declares, never from a guess about its text. A structure answer changes the
parser element it is about before the model is built (`apply_structure`); a text or link answer changes the built
model (`apply_text`), so element ids stay those of the original reading.

Not collected yet: `reading_disagreement` (the text layer is not kept beside a parser's answer) and a table that
was left as text because no grid could be made."""
import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.enums import ElementType, ParagraphBounds, RelationLayer, RelationType, TextRole
from indexer.contract.model import Element, Relation, RelationEndpoint
from indexer.contract.review import (
    Correction,
    ItemState,
    Override,
    ReviewStage,
    TextSource,
    TypoState,
    TypoSuggestion,
    UnresolvedItem,
    UnresolvedKind,
)
from indexer.contract.values import CharSpan, Origin, Provenance
from indexer.element_types.boundaries import is_body, neighbour
from indexer.element_types.bundle import element_ref
from indexer.element_types.html_content import first_table, parse_html
from indexer.ingestion.model_build import ModelBuild
from indexer.ingestion.parser_output import ParserOutput, readable_text

_CONTEXT_CHARS = 400


@dataclass(frozen=True)
class Answer:
    item: UnresolvedItem
    verdict: str
    value: Any = None
    # who was asked and how (`model_id`, `settings_hash`, `prompt`, `image`): reused only for the same (3.16)
    asked: Mapping[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        return {"item": self.item.to_contract(), "verdict": self.verdict, "value": self.value, "asked": self.asked}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Answer":
        return cls(UnresolvedItem.model_validate(data["item"]), data["verdict"], data.get("value"), data["asked"])


def _digest(value: Any) -> str:
    return canonical_hash(value).removeprefix("sha256:")[:32]


def text_source(element: Element, raw: Mapping[str, Any]) -> TextSource:
    """Where the element's characters come from, as the reading declares it (3.16)."""
    if raw.get("_ocr_layer"):
        return TextSource.EMBEDDED_OCR
    if element.provenance.origin == Origin.SOURCE or raw.get("_inferred_structure"):
        return TextSource.FILE
    return TextSource.IMAGE_READING


def _cells(raw: Mapping[str, Any]) -> list[list[dict[str, Any]]]:
    table = first_table((raw.get("content") or {}).get("html") or "")
    if table is None:
        return []
    return [[{"text": cell.get_text(" ", strip=True), "rowspan": int(cell.get("rowspan") or 1),
              "colspan": int(cell.get("colspan") or 1), "header": cell.name == "th"}
             for cell in row.find_all(["td", "th"], recursive=False)] for row in table.find_all("tr")]


def collect(output: ParserOutput, build: ModelBuild, stages: Sequence[ReviewStage] = tuple(ReviewStage)
            ) -> list[UnresolvedItem]:
    """The items of a built generation, in element order."""
    items: list[UnresolvedItem] = []
    elements = list(build.elements)
    linked = {relation.source.element_ref.element_id for relation in build.relations
              if relation.relation_type in (RelationType.CAPTION_OF, RelationType.FOOTNOTE_OF)}
    regions = {region.region_id: region for region in build.regions}

    def add(element: Element, kind: UnresolvedKind, raw, text: str, detail: dict[str, Any]) -> None:
        stage = ReviewStage.B if kind in (UnresolvedKind.LINE_BREAK, UnresolvedKind.PAGE_BOUNDARY) else ReviewStage.A
        if stage not in stages:
            return
        region = regions[element.region_ids[0]]
        location = element.source_locations[0]
        identity = {"region": region.region_key, "kind": kind.value, "element": element.element_id}
        items.append(UnresolvedItem(
            item_id=f"itm_{_digest(identity)}", document_id=element.document_id, generation=element.generation,
            stage=stage, kind=kind, source_unit_id=location.source_unit_id, region_key=region.region_key,
            element_ids=[element.element_id], source_location=location, state=ItemState.OPEN,
            text_source=text_source(element, raw), text=text, detail=detail,
            input_hash=canonical_hash({**identity, "text": text, "detail": detail})))

    def around(index: int) -> dict[str, str]:
        before = elements[index - 1].text[-_CONTEXT_CHARS:] if index else ""
        after = elements[index + 1].text[:_CONTEXT_CHARS] if index + 1 < len(elements) else ""
        return {"before": before, "after": after}

    whole_document = output.whole_document_parser  # chosen for the document, whatever the parser delivered: no stage b
    for index, element in enumerate(elements):
        if element.element_id not in build.raw_of or element.purpose.value == "notice":
            continue
        raw = output.elements[build.raw_of[element.element_id]]
        source = text_source(element, raw)
        is_text = element.element_type == ElementType.TEXT
        if element.element_type == ElementType.SECTION and str(raw.get("_heading_origin")) == "inferred":
            add(element, UnresolvedKind.HEADING_ROLE, raw, element.text, around(index))
        if element.element_type == ElementType.TABLE and raw.get("_inferred_structure") and _cells(raw):
            add(element, UnresolvedKind.TABLE_STRUCTURE, raw, element.text, {"rows": _cells(raw)})
        if not element.text.strip():
            continue
        if is_text and raw.get("_no_flow") and source != TextSource.EMBEDDED_OCR:
            unit = element.source_locations[0].source_unit_id
            candidates = [{"element_id": other.element_id, "text": other.text[-_CONTEXT_CHARS:]}
                          for other in elements if other.element_id != element.element_id and is_body(other)
                          and other.source_locations[0].source_unit_id == unit
                          and other.paragraph_bounds is not None]
            if candidates:
                add(element, UnresolvedKind.UNPLACED_TEXT, raw, element.text, {"candidates": candidates})
        if is_text and element.text_role in (TextRole.CAPTION, TextRole.FOOTNOTE) and element.element_id not in linked:
            unit = element.source_locations[0].source_unit_id
            targets = [{"element_id": other.element_id, "type": str(other.element_type),
                        "text": other.text[:_CONTEXT_CHARS]} for other in elements
                       if other.element_type in (ElementType.TABLE, ElementType.FIGURE)
                       and other.source_locations[0].source_unit_id == unit]
            if targets:
                add(element, UnresolvedKind.UNLINKED_NOTE, raw, element.text, {"targets": targets})
        if (element.element_type in (ElementType.TEXT, ElementType.SECTION)
                and source != TextSource.FILE):
            add(element, UnresolvedKind.TRANSCRIPTION, raw, element.text, {})
        if whole_document or not is_body(element):
            continue
        if element.paragraph_bounds == ParagraphBounds.UNSTATED and "\n" in element.text:
            add(element, UnresolvedKind.LINE_BREAK, raw, element.text, {})
        following = neighbour(elements, element, 1, frozenset(output.failed_pages))
        if following is not None and following.text.strip():
            add(element, UnresolvedKind.PAGE_BOUNDARY, raw, element.text[-_CONTEXT_CHARS:],
                {"next": following.text[:_CONTEXT_CHARS], "next_element_id": following.element_id})
    return items


# --- answers -----------------------------------------------------------------------------------------------------

def _values_kept(before: list[tuple[int, int, str]], after: list[tuple[int, int, str]]) -> bool:
    """Whether cells `(line, column, text)` hold the words and numbers of the cells before, each whole and in order:
    read by lines or read by columns. Cells may be merged, or split between words; a word is never cut, joined or
    reordered. A change that keeps neither reading order cannot be told from a value put elsewhere."""
    def words(cells, key):
        return [word for *_, text in sorted(cells, key=key) for word in text.split()]

    return any(words(before, key) == words(after, key) for key in (lambda cell: cell[:2], lambda cell: cell[1::-1]))


def _placed(rows: Sequence[Sequence[Mapping[str, Any]]]) -> list[tuple[int, int, str]]:
    """(line, column, text) of each cell, where a table of these rows shows it."""
    taken: set[tuple[int, int]] = set()
    placed = []
    for line, row in enumerate(rows):
        column = 0
        for cell in row:
            while (line, column) in taken:
                column += 1
            across = cell.get("colspan", 1)
            taken |= {(line + i, column + j) for i in range(cell.get("rowspan", 1)) for j in range(across)}
            placed.append((line, column, cell["text"]))
            column += across
    return placed


def _numbers(text: str) -> list[str]:
    return re.findall(r"\d+", text)


def _same_characters(before: str, after: str) -> bool:
    """Whether a line-break repair changed only blank space and line-end hyphens. Each such hyphen may be kept or
    dropped: the string alone does not say whether it belongs to the word (`COVID-19`) or only broke it."""
    pieces = (re.escape(re.sub(r"\s+", "", piece)) for piece in re.split(r"-(?=\s*\n)", before))
    return re.fullmatch("-?".join(pieces), re.sub(r"\s+", "", after)) is not None


def _table_html(rows: Any, item: UnresolvedItem) -> str | None:
    """The answered cells as a table; None when they are not a grid or, for the file's own text, change its words
    (`_values_kept`)."""
    if not isinstance(rows, list) or not rows or not all(isinstance(row, list) for row in rows):
        return None
    taken: set[tuple[int, int]] = set()
    markup = []
    for line, row in enumerate(rows):
        column, cells = 0, []
        for cell in row:
            if not isinstance(cell, Mapping) or not isinstance(cell.get("text"), str):
                return None
            down, across = cell.get("rowspan", 1), cell.get("colspan", 1)
            if not all(type(span) is int and 1 <= span <= 200 for span in (down, across)) or line + down > len(rows):
                return None
            while (line, column) in taken:
                column += 1
            covered = {(line + i, column + j) for i in range(down) for j in range(across)}
            if covered & taken:
                return None
            taken |= covered
            column += across
            tag = "th" if cell.get("header") is True else "td"
            cells.append(f'<{tag} rowspan="{down}" colspan="{across}">{html.escape(cell["text"])}</{tag}>')
        markup.append("<tr>" + "".join(cells) + "</tr>")
    if not taken:  # no cell: not a grid
        return None
    width = max(column for _, column in taken) + 1
    if len(taken) != width * len(rows):  # a hole: the rows do not make one grid
        return None
    if item.text_source == TextSource.FILE and not _values_kept(_placed(item.detail["rows"]), _placed(rows)):
        return None
    return "<table>" + "".join(markup) + "</table>"


def checked(item: UnresolvedItem, verdict: Any, value: Any) -> Answer | None:
    """The answer if it can be used: a listed verdict whose value passes the item's check (3.16 답의 검사). None:
    a malformed answer (the item failed)."""
    undetermined = Answer(item, "undetermined")
    if verdict == "undetermined":
        return undetermined
    if item.kind == UnresolvedKind.HEADING_ROLE:
        if verdict == "body":
            return Answer(item, "body")
        return Answer(item, "heading", value) if verdict == "heading" and type(value) is int and 1 <= value <= 6 \
            else None
    if item.kind == UnresolvedKind.TABLE_STRUCTURE:
        if verdict == "confirmed":
            return Answer(item, "confirmed")
        if verdict != "corrected":
            return None
        return Answer(item, "corrected", value) if _table_html(value, item) else undetermined
    if item.kind == UnresolvedKind.UNPLACED_TEXT:
        if verdict == "outside":
            return Answer(item, "outside")
        known = {candidate["element_id"] for candidate in item.detail["candidates"]}
        return Answer(item, "after", value) if verdict == "after" and value in known else None
    if item.kind == UnresolvedKind.UNLINKED_NOTE:
        if verdict == "none":
            return Answer(item, "none")
        known = {target["element_id"] for target in item.detail["targets"]}
        return Answer(item, "target", value) if verdict == "target" and value in known else None
    if item.kind in (UnresolvedKind.TRANSCRIPTION, UnresolvedKind.LINE_BREAK):
        if verdict == "unchanged":
            return Answer(item, "unchanged")
        if verdict != "corrected" or not isinstance(value, str) or not value.strip():
            return None
        if item.kind == UnresolvedKind.LINE_BREAK and (not _same_characters(item.text, value)
                                                       or _numbers(value) != _numbers(item.text)):
            return undetermined
        return Answer(item, "corrected", value)
    if verdict == "separate":
        return Answer(item, "separate")
    return Answer(item, "continues", value) if verdict == "continues" and value in ("space", "none") else None


def state_of(answer: Answer) -> ItemState:
    return ItemState.UNDETERMINED if answer.verdict == "undetermined" else ItemState.RESOLVED


def apply_structure(output: ParserOutput, build: ModelBuild, answers: Sequence[Answer]) -> ParserOutput:
    """The reading with its parser elements changed as the structure answers say. `build`: the model of `output`,
    which says what element each item is about."""
    elements: list[Any] = [dict(raw) for raw in output.elements]
    moves: list[tuple[int, int]] = []
    for answer in answers:
        index = build.raw_of.get(answer.item.element_id)
        if index is None:
            continue
        raw = elements[index]
        kind, verdict = answer.item.kind, answer.verdict
        if kind == UnresolvedKind.HEADING_ROLE and verdict in ("body", "heading"):
            text = readable_text(raw)
            raw.pop("_heading_origin", None)
            raw.pop("sub_category", None)
            raw["content"] = {"html": "", "text": text}
            raw["category"] = "paragraph" if verdict == "body" else f"heading{answer.value}"
            if verdict == "heading":
                raw["_heading_explicit"] = True
        elif kind == UnresolvedKind.TABLE_STRUCTURE and verdict == "corrected":
            markup = _table_html(answer.value, answer.item)
            raw["content"] = {"html": markup, "text": parse_html(markup).get_text(" ", strip=True)}
        elif kind == UnresolvedKind.UNPLACED_TEXT and verdict == "after":
            target = build.raw_of.get(answer.value)
            if target is not None:
                raw.pop("_no_flow", None)
                moves.append((index, target))
    order = list(range(len(elements)))
    for index, target in moves:
        order.remove(index)
        order.insert(order.index(target) + 1, index)
    return replace(output, elements=[elements[index] for index in order])


def apply_text(build: ModelBuild, answers: Sequence[Answer]) -> tuple[list[Element], list[Relation]]:
    """The elements with the answered text corrections and the relations the link answers add."""
    elements = {element.element_id: element for element in build.elements}
    relations = list(build.relations)
    for answer in answers:
        element = elements.get(answer.item.element_id)
        if element is None:
            continue
        if answer.item.kind in (UnresolvedKind.TRANSCRIPTION, UnresolvedKind.LINE_BREAK) \
                and answer.verdict == "corrected" and element.text == answer.item.text:
            correction = Correction(item_id=answer.item.item_id, kind=answer.item.kind, before=element.text,
                                    after=answer.value)
            elements[element.element_id] = element.model_copy(update={
                "text": answer.value, "corrections": [*element.corrections, correction]})
        elif answer.item.kind == UnresolvedKind.PAGE_BOUNDARY and answer.verdict == "continues":
            other = elements.get(answer.item.detail["next_element_id"])
            if other is not None:
                relations.append(_relation(RelationType.CONTINUES, other, element, answer.value))
        elif answer.item.kind == UnresolvedKind.UNLINKED_NOTE and answer.verdict == "target":
            target = elements.get(answer.value)
            if target is not None:
                kind = RelationType.CAPTION_OF if element.text_role == TextRole.CAPTION else RelationType.FOOTNOTE_OF
                relations.append(_relation(kind, element, target))
    return [elements[element.element_id] for element in build.elements], relations


def _relation(kind: RelationType, source: Element, target: Element, joint: str | None = None) -> Relation:
    """`joint` (a `continues` of text): whether a space goes between the two texts, kept in the relation id."""
    identity = {"type": kind, "source": source.element_id, "target": target.element_id}
    return Relation(
        relation_id="rel_" + _digest(identity) + (f"_{joint}" if joint else ""), document_id=source.document_id,
        generation=source.generation, relation_type=kind, layer=RelationLayer.STRUCTURAL,
        source=RelationEndpoint(element_ref=element_ref(source)),
        target=RelationEndpoint(element_ref=element_ref(target)),
        provenance=Provenance(origin=Origin.MODEL_GENERATED, confidence=None),
        evidence_locations=[*source.source_locations, *target.source_locations], usable_as_evidence=True)


# --- typo suggestions and the person's choices (3.16, 3.11) ------------------------------------------------------

def text_hash(element: Element) -> str:
    return canonical_hash(element.text)


def typo_key(element: Element, asked: Mapping[str, Any]) -> str:
    """What one request for suggestions was: the element, its text and who was asked (3.16)."""
    return canonical_hash({"element": element.element_id, "text": element.text, **asked})


def typo_elements(output: ParserOutput, build: ModelBuild) -> list[Element]:
    """The elements suggestions are made about: body and heading text the file itself holds."""
    return [element for element in build.elements
            if element.element_type in (ElementType.TEXT, ElementType.SECTION) and element.text.strip()
            and element.purpose.value != "notice" and element.element_id in build.raw_of
            and text_source(element, output.elements[build.raw_of[element.element_id]]) == TextSource.FILE]


def suggestion(element: Element, given: Mapping[str, Any]) -> TypoSuggestion | None:
    """A model's suggestion, only when `before` is what the element holds at that range."""
    start, end, before, after = (given.get(name) for name in ("start", "end", "before", "after"))
    if not (type(start) is int and type(end) is int and 0 <= start < end <= len(element.text)):
        return None
    if not isinstance(before, str) or not isinstance(after, str) or element.text[start:end] != before \
            or after == before:
        return None
    identity = {"element": element.element_id, "text": text_hash(element), "start": start, "end": end, "after": after}
    return TypoSuggestion(
        suggestion_id=f"typ_{_digest(identity)}", document_id=element.document_id,
        source_unit_id=element.source_locations[0].source_unit_id, element_id=element.element_id,
        range=CharSpan(start=start, end=end), before=before, after=after, input_hash=text_hash(element),
        state=TypoState.OPEN)


def stale(build: ModelBuild, suggestions: Sequence[TypoSuggestion]) -> list[TypoSuggestion]:
    """`suggestions` carried to `build` (before overrides): an open one whose text changed is stale."""
    hashes = {element.element_id: text_hash(element) for element in build.elements}
    return [item.model_copy(update={"state": TypoState.STALE})
            if item.state == TypoState.OPEN and hashes.get(item.element_id) != item.input_hash else item
            for item in suggestions]


def apply_overrides(elements: Sequence[Element], overrides: Sequence[Override]
                    ) -> tuple[list[Element], list[Override]]:
    """The elements with the person's changes. One whose text is not the text it was made on, or that overlaps
    another, is not applied: `needs_reconfirmation`."""
    by_id = {element.element_id: element for element in elements}
    state: dict[str, str] = {}
    changed: dict[str, Element] = {}
    for element_id in {item.target.element_id for item in overrides}:
        element = by_id.get(element_id)
        mine = sorted((item for item in overrides if item.target.element_id == element_id
                       and item.application_state != "withdrawn"),
                      key=lambda item: item.target.range.start, reverse=True)
        text, limit, corrections = element.text if element else "", None, []
        for item in mine:
            span = item.target.range
            if element is None or item.input_hash != text_hash(element) or (limit is not None and span.end > limit):
                state[item.override_id] = "needs_reconfirmation"
                continue
            corrections.append(Correction(item_id=item.override_id, kind="typo",
                                          before=element.text[span.start:span.end], after=item.value,
                                          origin="user"))
            text = text[:span.start] + item.value + text[span.end:]
            limit, state[item.override_id] = span.start, "applied"
        if corrections:
            changed[element_id] = element.model_copy(update={
                "text": text, "corrections": [*element.corrections, *reversed(corrections)],
                "provenance": element.provenance.model_copy(update={"override_id": corrections[-1].item_id})})
    return ([changed.get(element.element_id, element) for element in elements],
            [item.model_copy(update={"application_state": state.get(item.override_id, item.application_state)})
             for item in overrides])
