"""`read` (6.4): element view and code scans of a confirmed range over the stored text and structured values.

Nothing reads or parses an original file (structure 1.1): `view` reads the stored element of the snapshot
generation, `scan` compares stored text (`ExactMatchCondition`, the search service's occurrence rule) and stored
dataset values (`ValueCondition`, run as a `count` plan by `DatasetStore.execute`, so the 6.5 filter meaning and
unit rules — `one_basis`, `UNIT_MISMATCH`, `QUERY_AMBIGUOUS` — are the query's own). Semantic conditions are not
accepted.

A scan covers exactly the requested range (6.1 `completed_ranges`: never estimated): an `ElementRef.range` limits
the scan to its `char_span` (text elements) or its cells and rows (`cell_range`/`row_range`, tables); a
`SourceRange` limits it to the elements wholly inside its source units (`source_unit_ids` and the units of its
`source_locations`). A range the scan cannot honor exactly — `nodes`/`fields`, a span of a table, cells of a text,
a location narrower than its source unit (`char_span`, `bbox`, `a1_range`, `paragraph_path`, `attachment_path`), a
value condition whose column lies outside a cell range — is an unprocessed range of a `partial` result, or the
whole call is `unsupported` when nothing could be honored; a unit holding an element that reaches outside it is
scanned for the elements inside but stays unprocessed. `PerformedScope`: `target_ranges` = `scan_scope` as given,
`completed_ranges` = the given ranges scanned exactly, `unprocessed_ranges` = the others; `exhaustive` only on the
last page with nothing unprocessed.

Pre-provision check (4.9, 6.9): a view provides the element (and its neighbours) whole, checked by
`query.element_check_items` — for a dataset table also its header cells, which are the only cells a view returns
(the rows stay in the dataset). A scan match provides an excerpt of checked content (the element's
`assessment_item`; a grid table's cell values) and, for a dataset table, facts of the cells read in the range —
every header and row cell for an exact match, the filter column cells the `count` plan read
(`QueryResult.checked_ranges`) for a value condition — so those cells are checked too.
"""
from dataclasses import dataclass, field

from indexer.contract.base import canonical_hash
from indexer.contract.enums import CheckType, ElementType
from indexer.contract.model import Element
from indexer.contract.query import ColumnRef, QueryPlan, TableFilter
from indexer.contract.search import ExactMatchCondition
from indexer.contract.tools import ReadInput, ReadView, ScanMatch, ToolOutcome, ValueCondition
from indexer.contract.values import CheckedRange, Continuation, ElementRange, ElementRef, SourceRange
from indexer.element_types import default_registry
from indexer.element_types.bundle import element_ref
from indexer.search.service import assessment_item, dataset_occurrences, occurrences_in, rerank_text
from indexer.security import AssessmentItem
from indexer.store.base import decode_cursor, encode_cursor
from indexer.store.errors import StoreError
from indexer.store.model.coordinates import table_origin
from indexer.store.model.interface import DatasetStore, ModelStore
from indexer.store.publication.interface import PublicationStore
from indexer.tools.common import (
    EXCERPT_CHARS,
    NO_MORE,
    Input,
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    element_evidence,
    fail,
    performed,
    unsupported,
)
from indexer.tools.query import cells_item, covers, dataset_cells, element_check_items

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


def _ranged(element: Element, element_range: ElementRange) -> Element:
    """The part of `element` that `element_range` names (see `element_view`)."""
    cell_based = _cell_based(element)
    if element_range.kind == "char_span" and not cell_based:
        span = element_range.char_span
        return element.model_copy(update={"text": element.text[span.start:span.end]})
    data = element.extension.data if element.extension is not None else {}
    if element_range.kind in ("cell_range", "row_range") and cell_based and data.get("representation") != "dataset":
        cells = [cell for cell in data.get("cells") or () if covers(element_range, cell.get("row"), cell.get("col"))]
        if not cells:
            raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
        rows: dict[int, list[str]] = {}
        for cell in sorted(cells, key=lambda item: (item.get("row"), item.get("col"))):
            rows.setdefault(cell.get("row"), []).append(str((cell.get("value") or {}).get("raw") or ""))
        extension = element.extension.model_copy(update={"data": {**data, "cells": cells}})
        return element.model_copy(update={"text": "\n".join(" | ".join(values) for values in rows.values()),
                                          "extension": extension})
    raise fail("CAPABILITY_UNAVAILABLE", "이 범위는 요소 열람에서 제공할 수 없습니다.")


def element_view(models: ModelStore, element: Element, element_range: ElementRange | None = None,
                 before: int = 0, after: int = 0) -> ReadView:
    """The `ReadView` of one stored element (6.4): the range of it when given, the sibling context and the type
    bundle's capabilities. Shared by the `read` tool and the element view endpoint (10.2); access and the
    pre-provision check belong to the caller.

    Ranges are applied, never widened to the whole element: a `char_span` of a text element cuts its text; a cell
    or row range of a grid table keeps the cells in it (their text, row by row). A range the view cannot apply
    (a span of a table, cells of a dataset table — its rows are read with `query` —, diagram nodes, form fields)
    is `CAPABILITY_UNAVAILABLE`."""
    shown = _ranged(element, element_range) if element_range is not None else element
    context_elements: list[Element] = []
    if before or after:
        siblings = models.list_elements(element.document_id, element.generation,
                                        parent_element_id=element.parent_element_id, limit=10_000).items
        index = next((i for i, item in enumerate(siblings) if item.element_id == element.element_id), None)
        if index is not None:
            context_elements = siblings[max(0, index - before):index] + siblings[index + 1:index + 1 + after]
    bundle = _REGISTRY.get(element.element_type)
    capabilities = bundle.capabilities(element) if bundle else None
    if capabilities is None:
        raise fail("CAPABILITY_UNAVAILABLE", "the element type has no registered bundle")
    return ReadView(element=shown, context_elements=context_elements or None, capabilities=capabilities,
                    region_image_available=False, continuation=NO_MORE)


def read_view(models: ModelStore, datasets: DatasetStore, publication: PublicationStore, scope: RunScope,
              request: ReadInput) -> ToolRun:
    ref = request.element_ref
    _visible(publication, scope, ref)
    element = _element(models, ref)
    context = request.context
    view = element_view(models, element, ref.range, context.before if context else 0, context.after if context else 0)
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
                  assess=element_check_items(element, datasets), confidence=element.provenance.confidence)]
    for neighbour in view.context_elements or ():
        items.append(Item(evidence=element_evidence(neighbour, scope.snapshot_id), context_only=True,
                          content={"text": neighbour.text[:EXCERPT_CHARS], "context_of": element.element_id},
                          assess=element_check_items(neighbour, datasets),
                          confidence=neighbour.provenance.confidence))
    return items


# --- scan ---------------------------------------------------------------------------------------------------

# Location fields narrower than the source unit: a scan cannot keep to them (see the module text).
_NARROW = ("char_span", "bbox", "a1_range", "paragraph_path", "attachment_path")


@dataclass
class _Target:
    """An element to scan, limited to `within` (`None`: all of it), and the scope entries it came from."""
    element: Element
    within: ElementRange | None
    entries: set[int] = field(default_factory=set)


class _NotInRange(Exception):
    """A condition cannot be evaluated inside the target's range."""


def _cell_based(element: Element) -> bool:
    """Occurrences of a table are cells (grid cells or dataset header and rows), never text spans."""
    if element.element_type != ElementType.TABLE:
        return False
    extension = _REGISTRY[ElementType.TABLE].extension(element)
    return extension is not None and (extension.representation == "dataset" or bool(extension.cells))


def _honors(element: Element, within: ElementRange | None) -> bool:
    if within is None:
        return True
    if within.kind == "char_span":
        return not _cell_based(element)
    if within.kind in ("cell_range", "row_range"):
        return _cell_based(element)
    return False


def _scope_targets(models: ModelStore, publication: PublicationStore, scope: RunScope,
                   ranges: list[ElementRef | SourceRange], lost: set[int] | None = None
                   ) -> tuple[list[_Target], set[int], set[int]]:
    """The elements to scan, the scope entries the scan cannot honor and those it reads only in part. With `lost`
    (a saved scan rebuilt later), an entry whose elements no longer exist is collected there instead of failing."""
    targets: dict[str, _Target] = {}
    unhonored, partial = set(), set()
    count = 0

    def add(index: int, element: Element, within: ElementRange | None) -> None:
        nonlocal count
        key = canonical_hash([element.document_id, element.element_id,
                              within.to_contract() if within is not None else None])
        targets.setdefault(key, _Target(element, within)).entries.add(index)
        count += 1
        scope.check_deadline()
        if count > MAX_SCAN_ELEMENTS:
            raise fail("QUERY_LIMIT", "the scan range is larger than the scan limit")

    for index, item in enumerate(ranges):
        try:
            _scope_entry(models, publication, scope, index, item, add, unhonored, partial)
        except ToolFailure as failure:
            if lost is None or failure.error.code not in ("EVIDENCE_NOT_FOUND", "DOCUMENT_NOT_FOUND"):
                raise
            lost.add(index)
    ordered = sorted(targets.values(), key=lambda target: (target.element.document_id, target.element.element_id))
    return ordered, unhonored, partial


def _scope_entry(models: ModelStore, publication: PublicationStore, scope: RunScope, index: int,
                 item: ElementRef | SourceRange, add, unhonored: set[int], partial: set[int]) -> None:
    if isinstance(item, ElementRef):
        _visible(publication, scope, item)
        element = _element(models, item)
        if _honors(element, item.range):
            add(index, element, item.range)
        else:
            unhonored.add(index)
        return
    generation = publication.visible_generation(scope.snapshot_id, item.document_id)
    if generation is None:
        raise fail("DOCUMENT_NOT_FOUND", "문서를 찾을 수 없습니다.")
    locations = item.source_locations or []
    if any(getattr(location, name) is not None for location in locations for name in _NARROW):
        unhonored.add(index)
        return
    units = set(item.source_unit_ids or ()) | {location.source_unit_id for location in locations}
    regions = set(item.region_ids or ())
    cursor = None
    while True:
        page = models.list_elements(item.document_id, generation, cursor=cursor, limit=1000)
        for element in page.items:
            if regions and not regions & set(element.region_ids):
                continue
            if units:
                inside = [location.source_unit_id in units for location in element.source_locations]
                if not any(inside):
                    continue
                if not all(inside):  # the element reaches outside the requested units
                    partial.add(index)
                    continue
            add(index, element, None)
        if not page.continuation.has_more:
            return
        cursor = page.continuation.next_cursor


def _rows(datasets: DatasetStore, dataset_id: str) -> list:
    rows, start = [], 0
    while True:
        batch = datasets.list_rows(dataset_id, start, 1000)
        rows += batch
        if len(batch) < 1000:
            return rows
        start += len(batch)


def _dataset(datasets: DatasetStore, element: Element):
    extension = element.extension.data if element.extension and element.element_type == ElementType.TABLE else {}
    if extension.get("representation") != "dataset":
        return None
    record = datasets.get_dataset(extension["dataset_id"])
    if record is None or record.status != "ready":
        raise unsupported("the dataset is not ready")
    return record.dataset


def _exact(datasets: DatasetStore, scope: RunScope, target: _Target, condition: ExactMatchCondition
           ) -> tuple[str | None, list[AssessmentItem]]:
    """The condition's occurrences inside the target's range (search rule 5.4) on the element's source content:
    a dataset table's header cells and rows, a grid table's cells, otherwise the (spanned) text."""
    element, within = target.element, target.within
    dataset = _dataset(datasets, element)
    if dataset is not None:
        found = [item for item in dataset_occurrences(element, dataset, _rows(datasets, dataset.dataset_id),
                                                      [condition])
                 if covers(within, item.element_range.cell_range.start_row, item.element_range.cell_range.start_col)]
        cells = dataset_cells(element, dataset, datasets, [element_ref(element).model_copy(update={"range": within})],
                              scope.check_deadline)
        assess = [assessment_item(element), cells_item(element, dataset, cells)]
        return (element.text[:EXCERPT_CHARS] if found else None), assess
    if _cell_based(element):  # a grid table: its cells
        found = [item for item in occurrences_in(element, [condition])
                 if covers(within, item.element_range.cell_range.start_row, item.element_range.cell_range.start_col)]
        return (rerank_text(element)[:EXCERPT_CHARS] if found else None), [assessment_item(element)]
    text = element.text
    if within is not None:  # a char span: only its text is scanned
        text = text[within.char_span.start:within.char_span.end]
    found = occurrences_in(element.model_copy(update={"text": text}), [condition])
    if not found:
        return None, [assessment_item(element)]
    span = found[0].char_span
    return text[max(0, span.start - 80):span.end + 80], [assessment_item(element)]


def _value(datasets: DatasetStore, scope: RunScope, target: _Target, condition: ValueCondition
           ) -> tuple[str | None, list[AssessmentItem]]:
    """Rows of the element's dataset whose column `field` satisfies the condition: a `count` plan with the
    condition as its filter, so the dataset query's filter meaning and unit rules apply unchanged (6.5)."""
    element, within = target.element, target.within
    blank = condition.operator in ("is_blank", "not_blank")
    plan = QueryPlan(target=element_ref(element), operation="count", filters=[TableFilter(
        column=ColumnRef(column_name=condition.field), operator=condition.operator,
        value=None if blank else condition.value, blanks="exclude")])
    try:
        result = datasets.execute(scope.snapshot_id, plan)
    except StoreError as error:
        raise ToolFailure(error.error, unsupported=error.code == "CAPABILITY_UNAVAILABLE") from error
    dataset = _dataset(datasets, element)
    if dataset is None:
        raise unsupported("value conditions apply to dataset tables only")
    if within is not None and within.kind == "cell_range" and not any(
            within.cell_range.start_col <= ref.range.cell_range.end_col
            and ref.range.cell_range.start_col <= within.cell_range.end_col
            for ref in result.checked_ranges if ref.range is not None and ref.range.kind == "cell_range"):
        raise _NotInRange
    checked = {key: value for key, value in dataset_cells(element, dataset, datasets, list(result.checked_ranges),
                                                          scope.check_deadline).items()
               if covers(within, *key)}
    matched = {key: value for key, value in dataset_cells(element, dataset, datasets, list(result.source_ranges),
                                                          scope.check_deadline).items()
               if key in checked}
    assess = [assessment_item(element), cells_item(element, dataset, checked)]
    if not matched:
        return None, assess
    origin = table_origin(element.source_locations[0].a1_range or dataset.source_location.a1_range)
    lines = [f"row {row + origin[0]}: {condition.field} = {value}" for (row, _), value in sorted(matched.items())]
    return "\n".join(lines[:20]), assess


def _evaluate(datasets: DatasetStore, scope: RunScope, target: _Target,
              condition: ExactMatchCondition | ValueCondition) -> tuple[str | None, list[AssessmentItem]]:
    if isinstance(condition, ExactMatchCondition):
        return _exact(datasets, scope, target, condition)
    return _value(datasets, scope, target, condition)


def _scan(models: ModelStore, datasets: DatasetStore, publication: PublicationStore, scope: RunScope,
          request: ReadInput, lost: set[int] | None = None):
    """Every target × condition evaluated once: the matches, the whole checked input (one `Input` per target
    with the check items of everything the scan read there, matched or not) and the entries left unprocessed."""
    targets, unhonored, partial = _scope_targets(models, publication, scope, list(request.scan_scope), lost)
    given: list[CheckedRange] = list(request.scan_scope)
    matches: list[tuple[ElementRef, int, str, Element, list[AssessmentItem]]] = []
    inputs: list[Input] = []
    for target in targets:
        scope.check_deadline()
        read: dict[str, AssessmentItem] = {}
        for index, condition in enumerate(request.scan_conditions):
            try:
                excerpt, assess = _evaluate(datasets, scope, target, condition)
            except _NotInRange:
                unhonored |= target.entries
                continue
            read.update((item.content_hash, item) for item in assess)
            if excerpt is not None:
                ref = element_ref(target.element).model_copy(update={"range": target.within})
                matches.append((ref, index, excerpt, target.element, assess))
        inputs.append(Input([given[index] for index in sorted(target.entries)], list(read.values()),
                            target.element.generation))
    return matches, inputs, unhonored, partial


def read_scan(models: ModelStore, datasets: DatasetStore, publication: PublicationStore, scope: RunScope,
              request: ReadInput) -> ToolRun:
    for condition in request.scan_conditions:
        if isinstance(condition, ExactMatchCondition) and condition.expansion_values:
            raise fail("TOOL_INPUT_INVALID", "scan conditions are code-comparable values only")
    binding = canonical_hash({"operation": READ_SCAN, "snapshot": scope.snapshot_id,
                              "input": request.model_dump(mode="json", exclude={"cursor"})})
    try:
        start = int(decode_cursor(request.cursor, binding) or 0)
    except StoreError as error:
        raise fail("CURSOR_INVALID", "cursor was issued for other conditions") from error
    matches, inputs, unhonored, partial = _scan(models, datasets, publication, scope, request)
    given: list[CheckedRange] = list(request.scan_scope)
    left = unhonored | partial
    if len(unhonored) == len(given):
        raise unsupported("the scan range cannot be read exactly")
    page = matches[start:start + SCAN_PAGE]
    has_more = start + len(page) < len(matches)
    continuation = Continuation(has_more=has_more, next_cursor=encode_cursor(str(start + len(page)), binding)
                                if has_more else None)
    output = {"items": [ScanMatch(element_ref=ref, matched_condition=index, excerpt=excerpt).to_contract()
                        for ref, index, excerpt, _, _ in page],
              "continuation": continuation.to_contract(), "total_count": len(matches)}
    items = [_scan_item(scope, element, index, excerpt, assess) for _, index, excerpt, element, assess in page]
    scope_done = performed(CheckType.RANGE_SCAN, conditions=[condition.model_dump_json(exclude_unset=True)
                                                             for condition in request.scan_conditions],
                           target=given, completed=[item for i, item in enumerate(given) if i not in left],
                           unprocessed=[item for i, item in enumerate(given) if i in left],
                           continuation=continuation, exhaustive=not has_more and not left)
    if left:
        return ToolRun(ToolOutcome.PARTIAL, scope_done, output, items, inputs=inputs)
    if not matches:
        return ToolRun(ToolOutcome.EMPTY, scope_done, output, [], inputs=inputs)
    return ToolRun(ToolOutcome.OK, scope_done, output, items, inputs=inputs)


def _scan_item(scope: RunScope, element: Element, index: int, excerpt: str, assess: list[AssessmentItem]) -> Item:
    return Item(evidence=element_evidence(element, scope.snapshot_id, excerpt),
                content={"excerpt": excerpt, "matched_conditions": [index]}, assess=assess,
                confidence=element.provenance.confidence)


def scan_items(models: ModelStore, datasets: DatasetStore, scope: RunScope, request: ReadInput,
               matches: list[ScanMatch]) -> list[Item]:
    """The items of saved scan matches (resume): the same checks of the same range, nothing new is matched."""
    items = []
    for match in matches:
        ref = match.element_ref
        element = models.get_element(ref.document_id, ref.generation, ref.element_id)
        if element is None:
            continue
        _, assess = _evaluate(datasets, scope, _Target(element, ref.range), request.scan_conditions[
            match.matched_condition])
        items.append(_scan_item(scope, element, match.matched_condition, match.excerpt, assess))
    return items


def scan_inputs(models: ModelStore, datasets: DatasetStore, publication: PublicationStore, scope: RunScope,
                request: ReadInput) -> tuple[list[Input], list[CheckedRange]]:
    """The checked input of a saved scan, rebuilt with the first run's rule (`_scan`), and the scope entries that
    can no longer be rebuilt (their elements or documents are gone)."""
    lost: set[int] = set()
    _, inputs, _, _ = _scan(models, datasets, publication, scope, request, lost)
    return inputs, [item for index, item in enumerate(request.scan_scope) if index in lost]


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

