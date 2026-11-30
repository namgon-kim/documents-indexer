"""`TypeBundle.represent` (contract 2.7, 5.1): search representations of one element (plan P-06).

A representation is immutable and not bound to a generation: its `RepresentationId` is the canonical hash of the
5.1 immutable fields (`document_id`, `element_ids`, `kind`, `text`, `representation_version`, `element_type`,
`section_element_id`, `page_numbers`, `excluded_from_fact_search`), so the same content of the same document
gives the same id in every generation, another document gives another id, and any change gives a new id.

Rules of this version (`REPRESENTATION_VERSION`), ported from the PoC chunking:
- `block_chunk`: the element text under its heading path (`heading_prefix`, at most a third of the input budget),
  split at word boundaries with an overlap (`split_text_ranges`) so that every chunk fits `MAX_INPUT_BYTES`.
  One element per chunk; small paragraphs are not merged across elements.
- Page furniture (header, footer, page number) is not represented; a table of contents is represented but
  `excluded_from_fact_search` (structure 4.1).
- Tables (grid): one `table_summary` (caption, column labels, size) and `table_row` groups — each data row as
  `label: value` parts, consecutive rows grouped up to `ROW_GROUP_CHARS`. Tables loaded as a dataset: the
  `table_summary` and a `dataset_schema` from the element text (columns and their types), rows stay in the dataset.
- Model-generated kinds (`section_summary`, `document_overview`) are not produced here.
"""
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from indexer.contract.base import canonical_hash
from indexer.contract.capabilities import RepresentationKind
from indexer.contract.common import DocumentId, ElementId, RepresentationId
from indexer.contract.enums import ElementType, TextRole
from indexer.contract.model import Element, TableExtension
from indexer.contract.search import Representation
from indexer.embedding_input import (
    MAX_INPUT_BYTES,
    byte_size,
    context_prefix,
    embedding_text,
    heading_prefix,
    split_text,
    split_text_ranges,
)

REPRESENTATION_VERSION = "rep-1"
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
    max_bytes: int = MAX_INPUT_BYTES


def page_numbers(element: Element) -> list[int] | None:
    pages = sorted({location.page_number for location in element.source_locations
                    if location.page_number is not None})
    return pages or None


def representation(document_id: DocumentId, kind: RepresentationKind, element_ids: Sequence[ElementId], text: str,
                   element_type: ElementType | str, section_element_id: ElementId | None,
                   pages: list[int] | None, excluded: bool) -> Representation:
    fields = {"document_id": document_id, "element_ids": list(element_ids), "kind": RepresentationKind(kind),
              "text": text, "representation_version": REPRESENTATION_VERSION, "element_type": element_type,
              "section_element_id": section_element_id, "excluded_from_fact_search": excluded}
    if pages:
        fields["page_numbers"] = pages
    return Representation(
        representation_id=RepresentationId(canonical_hash(fields)),
        content_hash=canonical_hash({"text": text, "kind": kind, "representation_version": REPRESENTATION_VERSION}),
        **fields)


def _make(element: Element, kind: RepresentationKind, text: str, context: RepresentContext, *,
          excluded: bool = False) -> Representation:
    return representation(element.document_id, kind, [element.element_id], text, element.element_type,
                          context.section_element_id, page_numbers(element), excluded)


def _prefix(context: RepresentContext) -> str:
    return heading_prefix(context.section_path, context.max_bytes // 3)


def _join(prefix: str, body: str) -> str:
    return "\n".join(part for part in (prefix, body) if part)


def block_chunks(element: Element, body: str, context: RepresentContext, *,
                 kind: RepresentationKind = RepresentationKind.BLOCK_CHUNK, excluded: bool = False
                 ) -> list[Representation]:
    body = embedding_text(body)
    if not body:
        return []
    prefix = _prefix(context)
    available = max(16, context.max_bytes - byte_size(prefix) - 1)
    return [_make(element, kind, _join(prefix, part), context, excluded=excluded)
            for part, _, _ in split_text_ranges(body, chars=CHUNK_CHARS, max_bytes=available, overlap=CHUNK_OVERLAP)]


def default_represent(element: Element, context: RepresentContext) -> list[Representation]:
    """2.7 default: the common skeleton's `text` as block chunks."""
    if element.text_role in NOT_REPRESENTED_ROLES:
        return []
    return block_chunks(element, element.text, context, excluded=element.text_role in NOT_FACT_ROLES)


def section_represent(element: Element, context: RepresentContext) -> list[Representation]:
    """A section title under its parents' path (the title also prefixes the chunks of its content)."""
    return block_chunks(element, element.text, RepresentContext(context.section_path, element.element_id,
                                                                 max_bytes=context.max_bytes))


def _grouped(lines: Iterable[str], prefix: str, max_bytes: int) -> list[str]:
    available = max(16, max_bytes - byte_size(prefix) - 1)
    groups: list[str] = []
    current: list[str] = []
    for line in lines:
        pieces = [line] if byte_size(line) <= available and len(line) <= ROW_GROUP_CHARS else list(
            split_text(line, chars=ROW_GROUP_CHARS, max_bytes=available))
        for piece in pieces:
            candidate = "\n".join([*current, piece])
            if current and (len(candidate) > ROW_GROUP_CHARS or byte_size(candidate) > available):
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
    if extension.representation == "dataset":
        lines = element.text.splitlines()
        summary = _join(title, lines[0] if lines else "")
        reps = [_make(element, RepresentationKind.TABLE_SUMMARY,
                      _join(prefix, context_prefix(summary, context.max_bytes // 2)), context)]
        reps += block_chunks(element, element.text, context, kind=RepresentationKind.DATASET_SCHEMA)
        return reps
    labels = _column_labels(extension)
    header_text = " | ".join(dict.fromkeys(label for _, label in sorted(labels.items()) if label))
    summary = "\n".join(part for part in (title, f"열: {header_text}" if header_text else "",
                                          f"{extension.row_count}행 × {extension.column_count}열") if part)
    reps = [_make(element, RepresentationKind.TABLE_SUMMARY,
                  _join(prefix, context_prefix(summary, context.max_bytes - byte_size(prefix) - 1)), context)]
    rows: dict[int, list[str]] = {}
    for cell in sorted(extension.cells, key=lambda cell: (cell.row, cell.col)):
        text = embedding_text(cell.value.raw or "")
        if cell.is_header or not text:
            continue
        label = labels.get(cell.col, "")
        rows.setdefault(cell.row, []).append(f"{label}: {text}" if label else text)
    lines = [" | ".join(parts) for _, parts in sorted(rows.items())]
    row_prefix = _join(prefix, title)
    for group in _grouped(lines, row_prefix, context.max_bytes):
        reps.append(_make(element, RepresentationKind.TABLE_ROW, _join(row_prefix, group), context))
    if len(reps) == 1 and not lines:  # a grid of headers only: its text is still searchable
        reps += block_chunks(element, element.text, context)
    return reps


def represent_elements(elements: Sequence[Element], bundle_for: Callable[[str], object | None]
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

    result: dict[RepresentationId, Representation] = {}
    for element in elements:
        chain = sections(element)
        caption_id = ((element.extension.data.get("caption_element_id") if element.extension else None)
                      if element.known_type else None)
        caption = by_id[caption_id].text if caption_id in by_id else None
        context = RepresentContext(tuple(section.text for section in chain),
                                   chain[-1].element_id if chain else None, caption)
        bundle = bundle_for(element.element_type) if element.known_type else None
        represent = getattr(bundle, "represent", None)
        produced = represent(element, context) if represent is not None else default_represent(element, context)
        for item in produced:
            result.setdefault(item.representation_id, item)
    return list(result.values())
