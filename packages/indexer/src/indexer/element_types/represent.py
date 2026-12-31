"""`TypeBundle.represent` (contract 2.7, 5.1): search representations of one element (plan P-06).

A representation is immutable and not bound to a generation: its `RepresentationId` is the canonical hash of the
5.1 immutable fields (`document_id`, `element_ids`, `kind`, `text`, `representation_version`, `element_type`,
`section_element_id`, `page_numbers`, `excluded_from_fact_search`), so the same content of the same document
gives the same id in every generation, another document gives another id, and any change gives a new id.

Rules of this version (`REPRESENTATION_VERSION`), ported from the PoC chunking:
- Representations follow the document's structure and meaning units only; no embedding model's input limit
  applies here (each embedding space splits a representation its model cannot take whole, `search.embedding`).
- `block_chunk`: the element text under its heading path (`heading_prefix`), split at word boundaries into
  `CHUNK_CHARS` meaning units with an overlap (`split_text_ranges`).
  One element per chunk; small paragraphs are not merged across elements.
- Page furniture (header, footer, page number) is not represented; a table of contents is represented but
  `excluded_from_fact_search` (structure 4.1).
- Tables (grid): one `table_summary` (caption, column labels, size) and `table_row` groups — each data row as
  `label: value` parts, consecutive rows grouped up to `ROW_GROUP_CHARS`. Tables loaded as a dataset: the
  `table_summary` and a `dataset_schema` from the element text (columns and their types), rows stay in the dataset.
- Model-generated kinds (`section_summary`, `document_overview`) are not produced here.
"""
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from indexer.contract.base import canonical_hash
from indexer.contract.capabilities import RepresentationKind
from indexer.contract.common import DocumentId, ElementId, RepresentationId
from indexer.contract.enums import ElementType, RelationType, TextRole
from indexer.contract.model import Element, Relation, TableExtension
from indexer.contract.search import Representation
from indexer.contract.values import ElementPurpose
from indexer.embedding_input import (
    embedding_text,
    heading_prefix,
    split_text,
    split_text_ranges,
)

REPRESENTATION_VERSION = "rep-3"
CHUNK_CHARS = 1000
CHUNK_OVERLAP = 100
ROW_GROUP_CHARS = 1000
NOT_REPRESENTED_ROLES = frozenset({TextRole.HEADER, TextRole.FOOTER, TextRole.PAGE_NUMBER})
NOT_FACT_ROLES = frozenset({TextRole.TABLE_OF_CONTENTS})


@dataclass(frozen=True)
class RepresentContext:
    """What `represent` needs beyond the element: the titles of the enclosing sections (outermost first) and the
    nearest section's id (5.1 `section_element_id`)."""
    section_path: tuple[str, ...] = ()
    section_element_id: ElementId | None = None
    caption: str | None = None  # text of the element's caption element (tables, figures)


def page_numbers(element: Element) -> list[int] | None:
    pages = sorted({location.page_number for location in element.source_locations
                    if location.page_number is not None})
    return pages or None


def representation(document_id: DocumentId, kind: RepresentationKind, element_ids: Sequence[ElementId], text: str,
                   element_type: ElementType | str, section_element_id: ElementId | None,
                   pages: list[int] | None, excluded: bool, *, version: str = REPRESENTATION_VERSION) -> Representation:
    """`version`: the rule version; a generated representation's carries the digest of its input (search.overview)."""
    fields = {"document_id": document_id, "element_ids": list(element_ids), "kind": RepresentationKind(kind),
              "text": text, "representation_version": version, "element_type": element_type,
              "section_element_id": section_element_id, "excluded_from_fact_search": excluded}
    if pages:
        fields["page_numbers"] = pages
    return Representation(
        representation_id=RepresentationId(canonical_hash(fields)),
        content_hash=canonical_hash({"text": text, "kind": kind, "representation_version": version}),
        **fields)


def _make(element: Element, kind: RepresentationKind, text: str, context: RepresentContext, *,
          excluded: bool = False) -> Representation:
    return representation(element.document_id, kind, [element.element_id], text, element.element_type,
                          context.section_element_id, page_numbers(element), excluded)


def _prefix(context: RepresentContext) -> str:
    return heading_prefix(context.section_path)


def _join(prefix: str, body: str) -> str:
    return "\n".join(part for part in (prefix, body) if part)


def block_chunks(element: Element, body: str, context: RepresentContext, *,
                 kind: RepresentationKind = RepresentationKind.BLOCK_CHUNK, excluded: bool = False
                 ) -> list[Representation]:
    body = embedding_text(body)
    if not body:
        return []
    prefix = _prefix(context)
    return [_make(element, kind, _join(prefix, part), context, excluded=excluded)
            for part, _, _ in split_text_ranges(body, chars=CHUNK_CHARS, overlap=CHUNK_OVERLAP)]


def default_represent(element: Element, context: RepresentContext) -> list[Representation]:
    """2.7 default: the common skeleton's `text` as block chunks."""
    if element.text_role in NOT_REPRESENTED_ROLES:
        return []
    return block_chunks(element, element.text, context, excluded=element.text_role in NOT_FACT_ROLES)


def section_represent(element: Element, context: RepresentContext) -> list[Representation]:
    """A section title under its parents' path (the title also prefixes the chunks of its content)."""
    return block_chunks(element, element.text, RepresentContext(context.section_path, element.element_id))


ROW_KEY_CHARS = 120  # the leading cells a piece of a long row repeats, so each piece still names its row


def _row_pieces(line: str) -> list[str]:
    """A row longer than a group split at word boundaries; every piece after the first starts with the row's
    leading cells (its number, name or key), so a piece found alone still says which row it belongs to."""
    key = " | ".join(line.split(" | ")[:2])[:ROW_KEY_CHARS]
    room = max(ROW_GROUP_CHARS - len(key) - 5, ROW_GROUP_CHARS // 2)
    first, *rest = list(split_text(line, chars=room))
    return [first, *(f"{key} | … {piece}" for piece in rest)]


def _grouped(lines: Iterable[str]) -> list[str]:
    """Consecutive data rows grouped up to `ROW_GROUP_CHARS` (a longer row is split at word boundaries)."""
    groups: list[str] = []
    current: list[str] = []
    for line in lines:
        pieces = [line] if len(line) <= ROW_GROUP_CHARS else _row_pieces(line)
        for piece in pieces:
            candidate = "\n".join([*current, piece])
            if current and len(candidate) > ROW_GROUP_CHARS:
                groups.append("\n".join(current))
                current = []
            current.append(piece)
    if current:
        groups.append("\n".join(current))
    return groups


def _column_labels(extension: TableExtension) -> dict[int, str]:
    """Column index → label path of the column axis nodes covering it (outermost first)."""
    nodes = sorted((node for node in extension.axes if node.orientation == "column"), key=lambda node: node.level)
    labels: dict[int, list[str]] = {}
    for node in nodes:
        for column in range(node.span.start_col, node.span.end_col + 1):
            labels.setdefault(column, []).append(node.label)
    return {column: " > ".join(parts) for column, parts in labels.items()}


def table_represent(element: Element, extension: TableExtension | None, context: RepresentContext
                    ) -> list[Representation]:
    if extension is None:
        return default_represent(element, context)
    prefix = _prefix(context)
    title = embedding_text(context.caption or "")
    if extension.representation == "dataset" and not any(not cell.is_header for cell in extension.cells):
        # a large dataset table keeps its header only: its text is the column summary (design table-datasets §6.5);
        # a small one keeps every cell and is represented like a grid table (summary and rows)
        lines = element.text.splitlines()
        summary = _join(title, lines[0] if lines else "")
        reps = [_make(element, RepresentationKind.TABLE_SUMMARY,
                      _join(prefix, summary), context)]
        reps += block_chunks(element, element.text, context, kind=RepresentationKind.DATASET_SCHEMA)
        return reps
    labels = _column_labels(extension)
    header_text = " | ".join(dict.fromkeys(label for _, label in sorted(labels.items()) if label))
    summary = "\n".join(part for part in (title, f"열: {header_text}" if header_text else "",
                                          f"{extension.row_count}행 × {extension.column_count}열") if part)
    reps = [_make(element, RepresentationKind.TABLE_SUMMARY,
                  _join(prefix, summary), context)]
    rows: dict[int, list[str]] = {}
    for cell in sorted(extension.cells, key=lambda cell: (cell.row, cell.col)):
        text = embedding_text(cell.value.raw or "")
        if cell.is_header or not text:
            continue
        label = labels.get(cell.col, "")
        rows.setdefault(cell.row, []).append(f"{label}: {text}" if label else text)
    lines = [" | ".join(parts) for _, parts in sorted(rows.items())]
    row_prefix = _join(prefix, title)
    for group in _grouped(lines):
        reps.append(_make(element, RepresentationKind.TABLE_ROW, _join(row_prefix, group), context))
    if len(reps) == 1 and not lines:  # a grid of headers only: its text is still searchable
        reps += block_chunks(element, element.text, context)
    return reps


def heading_text(section: Element) -> str:
    """What a section says as the heading of what it holds: nothing for a notice (`Element.purpose`), which holds
    content without naming it. Every text that carries heading paths reads titles through this."""
    return "" if section.purpose == ElementPurpose.NOTICE else section.text or ""


def text_chains(elements: Sequence[Element], relations: Sequence[Relation]) -> dict[str, list[tuple[str, str]]]:
    """Body texts a review found to run on across a boundary (3.16 `continues`): first element id →
    [(following element id, what goes between)]."""
    texts = {element.element_id for element in elements if element.element_type == ElementType.TEXT}
    following = {}
    for relation in relations:
        source, target = relation.source.element_ref, relation.target.element_ref
        if relation.relation_type == RelationType.CONTINUES and source and target \
                and source.element_id in texts and target.element_id in texts:
            following[target.element_id] = (source.element_id, " " if relation.relation_id.endswith("_space") else "")
    chains = {}
    for head in set(following) - {later for later, _ in following.values()}:
        chain, current = [], head
        while current in following and following[current][0] not in {head, *(item for item, _ in chain)}:
            chain.append(following[current])
            current = following[current][0]
        chains[head] = chain
    return chains


@dataclass(frozen=True)
class TextRun:
    """The texts of one run (3.16 `continues`) in order; `between[i]` goes between parts i and i + 1."""
    parts: tuple[Element, ...]
    between: tuple[str, ...]

    @property
    def text(self) -> str:
        return self.parts[0].text + "".join(between + part.text
                                            for between, part in zip(self.between, self.parts[1:], strict=True))

    def position(self, element_id: str) -> int:
        return next(index for index, part in enumerate(self.parts) if part.element_id == element_id)

    def around(self, element_id: str) -> tuple[str, str]:
        """(the run's text before the element, the run's text after it)."""
        index, text = self.position(element_id), self.text
        start = sum(len(part.text) for part in self.parts[:index]) + sum(map(len, self.between[:index]))
        return text[:start], text[start + len(self.parts[index].text):]


def text_runs(relations: Sequence[Relation], element_of: Callable[[str], Element | None]) -> dict[str, TextRun]:
    """Element id → the run it is a part of; only the elements the links name are read."""
    linked = [relation for relation in relations if relation.relation_type == RelationType.CONTINUES]
    ids = {ref.element_ref.element_id for relation in linked for ref in (relation.source, relation.target)
           if ref.element_ref}
    elements = [element for element_id in sorted(ids) if (element := element_of(element_id)) is not None]
    by_id = {element.element_id: element for element in elements}
    runs = {}
    for head, chain in text_chains(elements, linked).items():
        run = TextRun((by_id[head], *(by_id[element_id] for element_id, _ in chain)),
                      tuple(between for _, between in chain))
        runs |= {part.element_id: run for part in run.parts}
    return runs


def _own_span(text: str, first: int, last: int) -> tuple[int, int]:
    """The range of `text` that holds characters `first` to `last` of `embedding_text(text)`. Normalization can join
    several characters into one, so a range is widened to the whole of what was joined."""
    segments: list[str] = []  # the pieces of `text` that are normalized each on its own
    for char in text:
        if segments and (unicodedata.combining(char)
                         or unicodedata.normalize("NFC", segments[-1] + char)
                         != unicodedata.normalize("NFC", segments[-1]) + unicodedata.normalize("NFC", char)):
            segments[-1] += char
        else:
            segments.append(char)
    normalized = [unicodedata.normalize("NFC", segment) for segment in segments]
    whole = unicodedata.normalize("NFC", text)
    if "".join(normalized) != whole:  # no position can be told apart: the element's whole text
        return 0, len(text)
    lead = len(whole) - len(whole.lstrip())
    first, last = first + lead, last + lead
    start, end, position, offset = 0, len(text), 0, 0
    for segment, piece in zip(segments, normalized, strict=True):
        if position <= first < position + len(piece):
            start = offset
        if position < last <= position + len(piece):
            end = offset + len(segment)
        position += len(piece)
        offset += len(segment)
    return start, end


def _run_representations(run: TextRun, context: RepresentContext
                         ) -> list[tuple[Representation, dict[ElementId, tuple[int, int]]]]:
    """Block chunks of a run. Each names only the parts whose text it holds, with the range of each part's text it
    holds, so a match is cited where it stands."""
    head = run.parts[0]
    if head.text_role in NOT_REPRESENTED_ROLES:
        return []
    texts = [embedding_text(part.text) for part in run.parts]
    body, offsets = "", []
    for index, text in enumerate(texts):
        body += run.between[index - 1] if index else ""
        offsets.append(len(body))
        body += text
    result = []
    for chunk, start, end in split_text_ranges(body, chars=CHUNK_CHARS, overlap=CHUNK_OVERLAP):
        covered = [(part, max(start - offset, 0), min(end - offset, len(text)))
                   for part, text, offset in zip(run.parts, texts, offsets, strict=True)
                   if start < offset + len(text) and offset < end]
        pages = sorted({page for part, _, _ in covered for page in page_numbers(part) or ()}) or None
        item = representation(head.document_id, RepresentationKind.BLOCK_CHUNK,
                              [part.element_id for part, _, _ in covered], _join(_prefix(context), chunk),
                              head.element_type, context.section_element_id, pages,
                              head.text_role in NOT_FACT_ROLES)
        # every part gets a range: without one a part would be read as holding the whole representation
        ranges = {part.element_id: _own_span(part.text, first, last) for part, first, last in covered}
        result.append((item, ranges))
    return result


def represent_elements(elements: Sequence[Element], bundle_for: Callable[[str], object | None],
                       relations: Sequence[Relation] = (),
                       ranges: dict[RepresentationId, dict[ElementId, tuple[int, int]]] | None = None
                       ) -> list[Representation]:
    """Representations of a whole generation, in element order: each element through its bundle's `represent`
    (unknown types and bundles without it use the default), with its section path and caption resolved here."""
    by_id = {element.element_id: element for element in elements}

    def sections(element: Element) -> list[Element]:
        chain, seen = [], set()
        parent = by_id.get(element.parent_element_id) if element.parent_element_id else None
        while parent is not None and parent.element_id not in seen:
            seen.add(parent.element_id)
            if parent.element_type == ElementType.SECTION:
                chain.append(parent)
            parent = by_id.get(parent.parent_element_id) if parent.parent_element_id else None
        return chain[::-1]

    runs = text_runs(relations, by_id.get)
    result: dict[RepresentationId, Representation] = {}
    for element in elements:
        if element.purpose == ElementPurpose.NOTICE:  # nothing to search on its own
            continue
        chain = sections(element)
        caption_id = ((element.extension.data.get("caption_element_id") if element.extension else None)
                      if element.known_type else None)
        caption = by_id[caption_id].text if caption_id in by_id else None
        context = RepresentContext(tuple(title for section in chain if (title := heading_text(section))),
                                   chain[-1].element_id if chain else None, caption)
        run = runs.get(element.element_id)
        if run is not None:
            head = run.parts[0]
            if element is head:
                for item, held in _run_representations(run, context):
                    result.setdefault(item.representation_id, item)
                    if ranges is not None:
                        ranges.setdefault(item.representation_id, held)
                continue
            # A membership has one quality status (the first part's): a part of another one is also represented on
            # its own, so a quality filter still finds it.
            if element.quality_status == head.quality_status:
                continue
        bundle = bundle_for(element.element_type) if element.known_type else None
        represent = getattr(bundle, "represent", None)
        produced = represent(element, context) if represent is not None else default_represent(element, context)
        for item in produced:
            result.setdefault(item.representation_id, item)
    return list(result.values())
