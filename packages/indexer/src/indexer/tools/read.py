"""`read` (6.4): element view and code scans of a confirmed range over the stored text and structured values.

Nothing reads or parses an original file (structure 1.1): `view` reads the stored element of the snapshot
generation, `scan` compares stored text (`ExactMatchCondition`, the search service's occurrence rule) and stored
dataset values (`ValueCondition`, the dataset query's filter meaning). Semantic conditions are not accepted.
"""
from indexer.contract.base import canonical_hash
from indexer.contract.enums import CheckType, ElementType
from indexer.contract.model import Element
from indexer.contract.query import FilterOperator
from indexer.contract.search import ExactMatchCondition
from indexer.contract.tools import ReadInput, ReadView, ScanMatch, ToolOutcome, ValueCondition
from indexer.contract.values import CheckedRange, Continuation, ElementRef, SourceRange
from indexer.element_types import default_registry
from indexer.element_types.bundle import element_ref
from indexer.search.service import assessment_item, dataset_occurrences, occurrences_in
from indexer.store.base import decode_cursor, encode_cursor
from indexer.store.errors import StoreError
from indexer.store.model.interface import DatasetStore, ModelStore
from indexer.store.model.query import Filter, dataset_of, fold, passes
from indexer.store.publication.interface import PublicationStore
from indexer.tools.common import (
    EXCERPT_CHARS,
    NO_MORE,
    Item,
    RunScope,
    ToolRun,
    element_evidence,
    fail,
    performed,
    unsupported,
)

READ_SCAN = "tool.read.scan"
SCAN_PAGE = 50
MAX_SCAN_ELEMENTS = 20_000
_REGISTRY = default_registry()


def _visible(publication: PublicationStore, scope: RunScope, ref: ElementRef) -> None:
    if publication.visible_generation(scope.snapshot_id, ref.document_id) != ref.generation:
        raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")


def _element(models: ModelStore, ref: ElementRef) -> Element:
    element = models.get_element(ref.document_id, ref.generation, ref.element_id)
    if element is None:
        raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
    return element


def _structure(element: Element, datasets: DatasetStore) -> dict | None:
    """Only the structure the model needs (6.2): table cells, dataset columns."""
    if element.element_type != ElementType.TABLE or element.extension is None:
        return None
    data = element.extension.data
    if data.get("representation") == "dataset" and data.get("dataset_id"):
        record = datasets.get_dataset(data["dataset_id"])
        if record is None:
            return None
        return {"dataset_columns": [{"ordinal": column.ordinal, "name": column.name, "unit": column.unit,
                                     "type": column.inferred_type.value} for column in record.dataset.columns],
                "row_count": record.dataset.row_count}
    cells = data.get("cells") or []
    return {"cells": [{"row": cell.get("row"), "col": cell.get("col"), "text": (cell.get("value") or {}).get("raw")}
                      for cell in cells[:400]], "cells_truncated": len(cells) > 400}


def read_view(models: ModelStore, datasets: DatasetStore, publication: PublicationStore, scope: RunScope,
              request: ReadInput) -> ToolRun:
    ref = request.element_ref
    _visible(publication, scope, ref)
    element = _element(models, ref)
    shown = element
    if ref.range is not None and ref.range.kind == "char_span":
        span = ref.range.char_span
        shown = element.model_copy(update={"text": element.text[span.start:span.end]})
    context_elements: list[Element] = []
    if request.context and (request.context.before or request.context.after):
        siblings = models.list_elements(element.document_id, element.generation,
                                        parent_element_id=element.parent_element_id, limit=10_000).items
        index = next((i for i, item in enumerate(siblings) if item.element_id == element.element_id), None)
        if index is not None:
            context_elements = (siblings[max(0, index - request.context.before):index]
                                + siblings[index + 1:index + 1 + request.context.after])
    bundle = _REGISTRY.get(element.element_type)
    capabilities = bundle.capabilities(element) if bundle else None
    if capabilities is None:
        raise fail("CAPABILITY_UNAVAILABLE", "the element type has no registered bundle")
    view = ReadView(element=shown, context_elements=context_elements or None, capabilities=capabilities,
                    region_image_available=False, continuation=NO_MORE)
    target = [ref.model_copy(update={"range": None}) if ref.range is None else ref]
    return ToolRun(ToolOutcome.OK, performed(CheckType.CONTENT_READ, conditions=[], target=target,
                                             completed=target, exhaustive=False),
                   view.to_contract(), view_items(datasets, scope, view, element))


def view_items(datasets: DatasetStore, scope: RunScope, view: ReadView, element: Element) -> list[Item]:
    """`element`: the stored element (the view may show a range of it)."""
    shown = view.element
    content = {"text": shown.text[:EXCERPT_CHARS * 4]}
    structure = _structure(element, datasets)
    if structure:
        content["structure"] = structure
    items = [Item(evidence=element_evidence(element, scope.snapshot_id, shown.text), content=content,
                  assess=[assessment_item(element)], confidence=element.provenance.confidence)]
    for neighbour in view.context_elements or ():
        items.append(Item(evidence=element_evidence(neighbour, scope.snapshot_id), context_only=True,
                          content={"text": neighbour.text[:EXCERPT_CHARS], "context_of": element.element_id},
                          assess=[assessment_item(neighbour)], confidence=neighbour.provenance.confidence))
    return items


# --- scan ---------------------------------------------------------------------------------------------------


def _scope_elements(models: ModelStore, publication: PublicationStore, scope: RunScope,
                    ranges: list[ElementRef | SourceRange]) -> list[Element]:
    found: dict[tuple, Element] = {}
    for item in ranges:
        if isinstance(item, ElementRef):
            _visible(publication, scope, item)
            element = _element(models, item)
            found[(element.document_id, element.element_id)] = element
            continue
        generation = publication.visible_generation(scope.snapshot_id, item.document_id)
        if generation is None:
            raise fail("DOCUMENT_NOT_FOUND", "문서를 찾을 수 없습니다.")
        units = set(item.source_unit_ids or ())
        regions = set(item.region_ids or ())
        cursor = None
        while True:
            page = models.list_elements(item.document_id, generation, cursor=cursor, limit=1000)
            for element in page.items:
                if units and not units & {location.source_unit_id for location in element.source_locations}:
                    continue
                if regions and not regions & set(element.region_ids):
                    continue
                found[(element.document_id, element.element_id)] = element
            if len(found) > MAX_SCAN_ELEMENTS:
                raise fail("QUERY_LIMIT", "the scan range is larger than the scan limit")
            if not page.continuation.has_more:
                break
            cursor = page.continuation.next_cursor
    return sorted(found.values(), key=lambda e: (e.document_id, e.element_id))


def _exact_occurrences(datasets: DatasetStore, element: Element, condition: ExactMatchCondition) -> list:
    """The condition's occurrences in the element's source content (search rule 5.4): a dataset table's header
    cells and rows, never its generated column summary; other elements through `occurrences_in`."""
    extension = element.extension.data if element.extension and element.element_type == "table" else {}
    if extension.get("representation") != "dataset":
        return occurrences_in(element, [condition])
    record = datasets.get_dataset(extension["dataset_id"])
    if record is None or record.status != "ready":
        raise unsupported("the dataset is not ready")
    rows, start = [], 0
    while True:
        batch = datasets.list_rows(record.dataset.dataset_id, start, 1000)
        rows += batch
        if len(batch) < 1000:
            break
        start += len(batch)
    return dataset_occurrences(element, record.dataset, rows, [condition])


def _value_matches(datasets: DatasetStore, element: Element, condition: ValueCondition) -> list[str]:
    """Rows of the element's dataset whose column `field` satisfies the condition (dataset filter meaning)."""
    probe = ReadProbe(element)
    try:
        dataset_id = dataset_of(element, probe)
    except StoreError as error:
        raise unsupported("value conditions apply to dataset tables only") from error
    record = datasets.get_dataset(dataset_id)
    if record is None or record.status != "ready":
        raise unsupported("the dataset is not ready")
    columns = [column for column in record.dataset.columns if fold(column.name) == fold(condition.field)]
    if len(columns) != 1:
        raise fail("QUERY_AMBIGUOUS", "the condition field does not name exactly one column")
    ordinal = columns[0].ordinal
    rule = Filter(ordinal, FilterOperator(condition.operator), condition.value, False)
    matches, start = [], 0
    while True:
        rows = datasets.list_rows(dataset_id, start, 1000)
        for row in rows:
            if row.row_kind != "total" and passes(rule, row.values.get(ordinal)):
                value = row.values.get(ordinal)
                matches.append(f"row {row.source_row}: {condition.field} = {value.raw if value else ''}")
        if len(rows) < 1000:
            break
        start += len(rows)
    return matches


class ReadProbe:
    """`dataset_of` reads only the target's element type."""

    def __init__(self, element: Element):
        self.target = element_ref(element)


def read_scan(models: ModelStore, datasets: DatasetStore, publication: PublicationStore, scope: RunScope,
              request: ReadInput) -> ToolRun:
    for condition in request.scan_conditions:
        if isinstance(condition, ExactMatchCondition) and condition.expansion_values:
            raise fail("TOOL_INPUT_INVALID", "scan conditions are code-comparable values only")
    elements = _scope_elements(models, publication, scope, list(request.scan_scope))
    binding = canonical_hash({"operation": READ_SCAN, "snapshot": scope.snapshot_id,
                              "input": request.model_dump(mode="json", exclude={"cursor"})})
    try:
        start = int(decode_cursor(request.cursor, binding) or 0)
    except StoreError as error:
        raise fail("CURSOR_INVALID", "cursor was issued for other conditions") from error
    matches: list[tuple[Element, int, str]] = []
    for element in elements:
        for index, condition in enumerate(request.scan_conditions):
            if isinstance(condition, ExactMatchCondition):
                found = _exact_occurrences(datasets, element, condition)
                if found:
                    span = found[0].char_span
                    excerpt = (element.text[max(0, span.start - 80):span.end + 80] if span
                               else element.text[:EXCERPT_CHARS])
                    matches.append((element, index, excerpt))
            else:
                rows = _value_matches(datasets, element, condition)
                if rows:
                    matches.append((element, index, "\n".join(rows[:20])))
    page = matches[start:start + SCAN_PAGE]
    has_more = start + len(page) < len(matches)
    continuation = Continuation(has_more=has_more, next_cursor=encode_cursor(str(start + len(page)), binding)
                                if has_more else None)
    target: list[CheckedRange] = list(request.scan_scope)
    output = {"items": [ScanMatch(element_ref=element_ref(element), matched_condition=index,
                                  excerpt=excerpt).to_contract() for element, index, excerpt in page],
              "continuation": continuation.to_contract(), "total_count": len(matches)}
    items = scan_items(models, scope, [(element_ref(element), index, excerpt) for element, index, excerpt in page])
    scope_done = performed(CheckType.RANGE_SCAN, conditions=[condition.model_dump_json(exclude_unset=True)
                                                             for condition in request.scan_conditions],
                           target=target, completed=target, continuation=continuation, exhaustive=not has_more)
    if not matches:
        return ToolRun(ToolOutcome.EMPTY, scope_done, output, [])
    return ToolRun(ToolOutcome.OK, scope_done, output, items)


def scan_items(models: ModelStore, scope: RunScope, matches: list[tuple[ElementRef, int, str]]) -> list[Item]:
    items = []
    for ref, index, excerpt in matches:
        element = models.get_element(ref.document_id, ref.generation, ref.element_id)
        if element is None:
            continue
        items.append(Item(evidence=element_evidence(element, scope.snapshot_id, excerpt),
                          content={"excerpt": excerpt, "matched_conditions": [index]},
                          assess=[assessment_item(element)], confidence=element.provenance.confidence))
    return items


def run_read(models: ModelStore, datasets: DatasetStore, publication: PublicationStore, scope: RunScope,
             request: ReadInput) -> ToolRun:
    if request.mode == "view":
        return read_view(models, datasets, publication, scope, request)
    return read_scan(models, datasets, publication, scope, request)


def direct_refs(request: ReadInput) -> tuple[list[ElementRef], list[str]]:
    """Element references and document ids the input names directly (6.9 검사 4)."""
    refs = [request.element_ref] if request.element_ref else []
    documents: list[str] = []
    for item in request.scan_scope or ():
        if isinstance(item, ElementRef):
            refs.append(item)
        else:
            documents.append(item.document_id)
    return refs, documents

