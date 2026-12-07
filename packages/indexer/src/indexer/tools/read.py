"""`read` (6.4): element view and code scans of a confirmed range over the stored text and structured values.

Nothing reads or parses an original file (structure 1.1): `view` reads the stored element of the snapshot
generation, `scan` compares stored text (`ExactMatchCondition`, the search service's occurrence rule; a dataset
table's cells come from its cells layer) and dataset values (`ValueCondition`, run as SQL on the table's query
view, so values compare in the column's base unit as a query reads them). Semantic conditions are not accepted.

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
`query.element_check_items` — for a dataset table also its header cells; a ranged view of a large dataset table
also the cells it shows. A scan match provides an excerpt of checked content (the element's `assessment_item`; a
grid table's cell values) and, for a dataset table, the header cells and the matched cells (design table-datasets
§11: the cells provided, not every row read).
"""
import re
from dataclasses import dataclass, field

from indexer.contract.base import canonical_hash
from indexer.contract.enums import CheckType, ElementType
from indexer.contract.model import Element
from indexer.contract.search import ExactMatchCondition
from indexer.contract.source_units import EvidenceKind
from indexer.contract.tools import ReadInput, ReadView, ScanMatch, ToolOutcome, ValueCondition
from indexer.contract.values import (
    CheckedRange,
    Continuation,
    ElementRange,
    ElementRef,
    Origin,
    Provenance,
    SourceRange,
)
from indexer.datasets.access import CandidatesCut, DatasetAccess, keeps_all_cells
from indexer.datasets.errors import DatasetQueryError
from indexer.datasets.query import QueryTarget
from indexer.datasets.views import quote
from indexer.element_types import default_registry
from indexer.element_types.bundle import element_ref
from indexer.search.service import assessment_item, matched_spans, occurrences_in, rerank_text
from indexer.security import AssessmentItem, assessment_value, make_item
from indexer.store.base import decode_cursor, encode_cursor
from indexer.store.errors import StoreError
from indexer.store.model.interface import ModelStore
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
    make_evidence,
    performed,
    tool_error,
    unsupported,
)

VIEW_ROWS = 200  # rows of a large dataset table a ranged view shows (design table-datasets §12)


def covers(element_range: ElementRange | None, row: int, col: int) -> bool:
    """A table cell lies in a 2.5.2 range (`None`: the whole element); only cell and row ranges name cells."""
    if element_range is None:
        return True
    if element_range.kind == "cell_range":
        cells = element_range.cell_range
        return cells.start_row <= row <= cells.end_row and cells.start_col <= col <= cells.end_col
    if element_range.kind == "row_range":
        return element_range.row_range.start_row <= row <= element_range.row_range.end_row
    return False
from indexer.tools.query import cells_item, element_check_items, header_cells, keeps_every_cell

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


def _structure(element: Element, datasets: DatasetAccess | None) -> dict | None:
    """Only the structure the model needs (6.2): table cells, dataset columns."""
    if element.element_type != ElementType.TABLE or element.extension is None:
        return None
    data = element.extension.data
    dataset = datasets.dataset(element) if datasets is not None else None
    if dataset is not None:
        return {"dataset_columns": [{"name": column.name, "type": column.value_type.value, "unit": column.unit,
                                     "role": column.role} for column in dataset.columns],
                "row_count": dataset.row_count, "shape": dataset.shape, "structure": dataset.structure_state}
    cells = data.get("cells") or []
    return {"cells": [{"row": cell.get("row"), "col": cell.get("col"), "text": (cell.get("value") or {}).get("raw")}
                      for cell in cells[:400]], "cells_truncated": len(cells) > 400}


def _dataset_range_cells(element: Element, element_range: ElementRange, datasets: DatasetAccess | None) -> list:
    """The cells of a range of a large dataset table, read from its cells layer (at most `VIEW_ROWS` rows)."""
    dataset = datasets.dataset(element) if datasets is not None else None
    if dataset is None:
        raise fail("CAPABILITY_UNAVAILABLE", "이 범위는 요소 열람에서 제공할 수 없습니다.")
    if element_range.kind == "row_range":
        rows = (element_range.row_range.start_row, element_range.row_range.end_row)
        columns = None
    else:
        rows = (element_range.cell_range.start_row, element_range.cell_range.end_row)
        columns = (element_range.cell_range.start_col, element_range.cell_range.end_col)
    rows = (rows[0], min(rows[1], rows[0] + VIEW_ROWS - 1))
    try:
        found = datasets.cells(element_ref(element), element, dataset, rows=rows, columns=columns)
    except DatasetQueryError as error:
        raise ToolFailure(tool_error(error.code, error.message)) from error
    headers = {(cell["row"], cell["col"]) for cell in element.extension.data.get("cells") or ()}
    quality = element.quality_status.value if hasattr(element.quality_status, "value") else element.quality_status
    return [{"row": row, "col": col, "row_span": 1, "col_span": 1,
             "value": {"raw": text, "value": text, "value_type": "text"}, "is_header": (row, col) in headers,
             "provenance": element.provenance.to_contract(), "quality_status": quality}
            for (row, col), text in sorted(found.items())]


def _ranged(element: Element, element_range: ElementRange, datasets: DatasetAccess | None = None) -> Element:
    """The part of `element` that `element_range` names (see `element_view`)."""
    cell_based = _cell_based(element)
    if element_range.kind == "char_span" and not cell_based:
        span = element_range.char_span
        return element.model_copy(update={"text": element.text[span.start:span.end]})
    data = element.extension.data if element.extension is not None else {}
    if element_range.kind in ("cell_range", "row_range") and cell_based:
        if data.get("representation") == "dataset" and not _keeps_cells(element, datasets):
            cells = _dataset_range_cells(element, element_range, datasets)
        else:
            cells = [cell for cell in data.get("cells") or ()
                     if covers(element_range, cell.get("row"), cell.get("col"))]
        if not cells:
            raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
        rows: dict[int, list[str]] = {}
        for cell in sorted(cells, key=lambda item: (item.get("row"), item.get("col"))):
            rows.setdefault(cell.get("row"), []).append(str((cell.get("value") or {}).get("raw") or ""))
        extension = element.extension.model_copy(update={"data": {**data, "cells": cells}})
        return element.model_copy(update={"text": "\n".join(" | ".join(values) for values in rows.values()),
                                          "extension": extension})
    raise fail("CAPABILITY_UNAVAILABLE", "이 범위는 요소 열람에서 제공할 수 없습니다.")


def _keeps_cells(element: Element, datasets: DatasetAccess | None) -> bool:
    dataset = datasets.dataset(element) if datasets is not None else None
    if dataset is None:
        return any(not cell.get("is_header") for cell in element.extension.data.get("cells") or ())
    return keeps_all_cells(element, dataset)


def element_view(models: ModelStore, element: Element, element_range: ElementRange | None = None,
                 before: int = 0, after: int = 0, *, datasets: DatasetAccess | None = None) -> ReadView:
    """The `ReadView` of one stored element (6.4): the range of it when given, the sibling context and the type
    bundle's capabilities. Shared by the `read` tool and the element view endpoint (10.2); access and the
    pre-provision check belong to the caller.

    Ranges are applied, never widened to the whole element: a `char_span` of a text element cuts its text; a cell
    or row range of a grid table keeps the cells in it (their text, row by row). A range the view cannot apply
    (a span of a table, diagram nodes, form fields) is `CAPABILITY_UNAVAILABLE`. A range of a large dataset table
    is read from its cells layer, at most `VIEW_ROWS` rows (design table-datasets §12)."""
    shown = _ranged(element, element_range, datasets) if element_range is not None else element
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


def read_view(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
              request: ReadInput) -> ToolRun:
    ref = request.element_ref
    _visible(publication, scope, ref)
    element = _element(models, ref)
    context = request.context
    view = element_view(models, element, ref.range, context.before if context else 0, context.after if context else 0,
                        datasets=datasets)
    target = [ref.model_copy(update={"range": None}) if ref.range is None else ref]
    return ToolRun(ToolOutcome.OK, performed(CheckType.CONTENT_READ, conditions=[], target=target,
                                             completed=target, exhaustive=False),
                   view.to_contract(), view_items(datasets, scope, view, element))


def view_items(datasets: DatasetAccess, scope: RunScope, view: ReadView, element: Element) -> list[Item]:
    """`element`: the stored element (the view may show a range of it)."""
    shown = view.element
    content = {"text": shown.text[:EXCERPT_CHARS * 4]}
    structure = _structure(element, datasets)
    if structure:
        content["structure"] = structure
    assess = element_check_items(element, datasets)
    assess += shown_cells_items(element, shown)  # a range of a large dataset table: the cells shown
    items = [Item(evidence=element_evidence(element, scope.snapshot_id, shown.text), content=content,
                  assess=assess, confidence=element.provenance.confidence)]
    for neighbour in view.context_elements or ():
        items.append(Item(evidence=element_evidence(neighbour, scope.snapshot_id), context_only=True,
                          content={"text": neighbour.text[:EXCERPT_CHARS], "context_of": element.element_id},
                          assess=element_check_items(neighbour, datasets),
                          confidence=neighbour.provenance.confidence))
    return items


def shown_cells_items(element: Element, shown: Element) -> list[AssessmentItem]:
    """The check item of the cells a ranged view of a large dataset table shows, read from its cells layer; none
    when the view shows only cells the stored element holds (they are checked with the element)."""
    cells = _dataset_cells_shown(shown)
    stored = {(cell["row"], cell["col"]) for cell in (element.extension.data.get("cells") or ()
                                                      if element.extension is not None else ())}
    if not cells or set(cells) <= stored:
        return []
    return [cells_item(element, element.source_locations[0], cells)]


def _dataset_cells_shown(shown: Element) -> dict:
    data = shown.extension.data if shown.extension is not None else {}
    if data.get("representation") != "dataset":
        return {}
    return {(cell["row"], cell["col"]): (cell.get("value") or {}).get("raw") or "" for cell in data.get("cells") or ()}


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


def _dataset(datasets: DatasetAccess, element: Element):
    if not (element.extension and element.element_type == ElementType.TABLE
            and element.extension.data.get("representation") == "dataset"):
        return None
    dataset = datasets.dataset(element)
    if dataset is None:
        raise unsupported("the dataset is not ready")
    return dataset


def _exact(datasets: DatasetAccess, scope: RunScope, target: _Target, condition: ExactMatchCondition
           ) -> tuple[str | None, list[AssessmentItem]]:
    """The condition's occurrences inside the target's range (search rule 5.4) on the element's source content:
    a dataset table's cells (candidates from its cells layer, confirmed by the same rule), a grid table's cells,
    otherwise the (spanned) text."""
    element, within = target.element, target.within
    dataset = _dataset(datasets, element)
    if dataset is not None and keeps_every_cell(element):  # a small table: its cells, checked with the element
        found = [item for item in occurrences_in(element, [condition])
                 if covers(within, item.element_range.cell_range.start_row, item.element_range.cell_range.start_col)]
        return (rerank_text(element)[:EXCERPT_CHARS] if found else None), [assessment_item(element)]
    if dataset is not None:
        try:
            candidates = datasets.candidates(element_ref(element), element, dataset, list(condition.values))
        except CandidatesCut:
            raise _NotInRange from None  # the table cannot be scanned exactly: an unprocessed range
        except DatasetQueryError as error:
            raise ToolFailure(tool_error(error.code, error.message)) from error
        matched = {key: text for key, text in (header_cells(element) | candidates).items()
                   if covers(within, *key) and matched_spans(text, [condition])}
        assess = [assessment_item(element), cells_item(element, dataset.source_location,
                                                       header_cells(element) | matched)]
        return (element.text[:EXCERPT_CHARS] if matched else None), assess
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


_OPERATORS = {"eq": "=", "ne": "<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}


def _value_sql(column: str, condition: ValueCondition) -> str:
    """The SQL condition of a value condition on a column of the table view (numbers in their base unit)."""
    name = quote(column)
    if condition.operator == "is_blank":
        return f"{name} IS NULL"
    if condition.operator == "not_blank":
        return f"{name} IS NOT NULL"
    value = condition.value
    amount = value.amount() if value is not None else None
    if amount is not None and condition.operator != "contains":
        return f"{name} {_OPERATORS[condition.operator]} {amount[0]:f}"
    text = (value.raw if value is not None and value.raw is not None else str(value.value if value else ""))
    literal = "'" + text.replace("'", "''") + "'"
    if condition.operator == "contains":
        return f"contains(lower(CAST({name} AS VARCHAR)), lower({literal}))"
    return f"CAST({name} AS VARCHAR) {_OPERATORS[condition.operator]} {literal}"


def _value(datasets: DatasetAccess, scope: RunScope, target: _Target, condition: ValueCondition
           ) -> tuple[str | None, list[AssessmentItem]]:
    """Rows of the element's dataset whose column `field` satisfies the condition, run on the table's view (the
    same view and units a query reads)."""
    element, within = target.element, target.within
    dataset = _dataset(datasets, element)
    if dataset is None:
        raise unsupported("value conditions apply to dataset tables only")
    column = next((item for item in dataset.columns if item.name == condition.field), None)
    if column is None:
        raise fail("TOOL_INPUT_INVALID", f"the table has no column {condition.field!r}")
    value = condition.value
    if value is not None and value.unit_state == "confirmed" and value.unit and column.unit_state == "confirmed" \
            and column.unit and value.unit != column.unit:
        raise fail("TOOL_INPUT_INVALID", f"the value's unit {value.unit!r} is not the column's unit "
                                         f"{column.unit!r}")
    if value is not None and value.value_type == "percent" and column.value_type != "percent":
        raise fail("TOOL_INPUT_INVALID", "a percent value cannot be compared with a column of amounts")
    if within is not None and within.kind == "cell_range" and not any(
            within.cell_range.start_col <= col <= within.cell_range.end_col for col in column.src_cols):
        raise _NotInRange
    rows = ""
    if within is not None and within.kind in ("cell_range", "row_range"):
        span = within.cell_range if within.kind == "cell_range" else within.row_range
        rows = f" AND _row BETWEEN {int(span.start_row)} AND {int(span.end_row)}"
    sql = (f"SELECT _row, {quote(column.name)} FROM t WHERE {_value_sql(column.name, condition)}{rows} "
           f"ORDER BY _row LIMIT 20")
    try:
        result = datasets.query([QueryTarget("t", element_ref(element), element, dataset)], sql, "read scan")
    except DatasetQueryError as error:
        raise ToolFailure(tool_error(error.code, error.message)) from error
    col = column.src_cols[0] if column.src_cols else 0
    matched = {(int(row[0].value), col): row[1].raw or "" for row in result.rows if row[0].value is not None}
    assess = [assessment_item(element), cells_item(element, dataset.source_location, header_cells(element) | matched)]
    if not matched:
        return None, assess
    lines = [f"row {row}: {condition.field} = {value}" for (row, _), value in sorted(matched.items())]
    return "\n".join(lines[:20]), assess


def _evaluate(datasets: DatasetAccess, scope: RunScope, target: _Target,
              condition: ExactMatchCondition | ValueCondition) -> tuple[str | None, list[AssessmentItem]]:
    if isinstance(condition, ExactMatchCondition):
        return _exact(datasets, scope, target, condition)
    return _value(datasets, scope, target, condition)


def _scan(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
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


def read_scan(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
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


def scan_items(models: ModelStore, datasets: DatasetAccess, scope: RunScope, request: ReadInput,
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


def scan_inputs(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
                request: ReadInput) -> tuple[list[Input], list[CheckedRange]]:
    """The checked input of a saved scan, rebuilt with the first run's rule (`_scan`), and the scope entries that
    can no longer be rebuilt (their elements or documents are gone)."""
    lost: set[int] = set()
    _, inputs, _, _ = _scan(models, datasets, publication, scope, request, lost)
    return inputs, [item for index, item in enumerate(request.scan_scope) if index in lost]


def run_read(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
             request: ReadInput) -> ToolRun:
    if request.mode == "view":
        return read_view(models, datasets, publication, scope, request)
    if request.mode == "overview":
        return read_overview(models, publication, scope, request)
    if request.mode == "elements":
        return read_elements(models, datasets, publication, scope, request)
    return read_scan(models, datasets, publication, scope, request)


def direct_refs(request: ReadInput) -> tuple[list[ElementRef], list[str]]:
    """Element references and document ids the input names directly (6.9 검사 4)."""
    refs = [request.element_ref] if request.element_ref else []
    refs += list(request.element_refs or ())
    documents: list[str] = list(request.document_ids or ())
    for item in request.scan_scope or ():
        if isinstance(item, ElementRef):
            refs.append(item)
        else:
            documents.append(item.document_id)
    return refs, documents



# --- overview (beyond 6.4) -------------------------------------------------------------------------------------


def _overview_entry(models: ModelStore, scope: RunScope, document_id: str, generation: int, entry: dict) -> Item | None:
    """One entry of an overview read: a generated summary (context, never evidence: its sources lead to the
    content), a section title of the outline, or the content no summary covers. The text is checked before
    provision like any content of the document (4.9, 6.9). `Item.key` names the entry itself (its representation),
    so provision is decided per entry even when two entries point at the same element."""
    anchor = models.get_element(document_id, generation, entry["anchor"])
    if anchor is None:
        return None
    text = entry["text"]
    generated = entry.get("representation_id") is not None
    if generated:
        evidence = make_evidence(kind="element", document_ids=[document_id], element_ref=element_ref(anchor),
                                 snapshot_id=scope.snapshot_id, source_locations=list(anchor.source_locations),
                                 excerpt=text[:EXCERPT_CHARS], values=[],
                                 provenance=Provenance(origin=Origin.MODEL_GENERATED, confidence=None),
                                 quality_status=anchor.quality_status)
        units = sorted({location.source_unit_id for location in anchor.source_locations})
        assess = [make_item(SourceRange(document_id=document_id, source_unit_ids=units or None), EvidenceKind.BODY_TEXT,
                            assessment_value(EvidenceKind.BODY_TEXT, text=text))] if units else []
    else:
        evidence, assess = element_evidence(anchor, scope.snapshot_id), element_check_items(anchor, None)
    content = {"kind": entry["kind"], "document_id": document_id, "text": text[:EXCERPT_CHARS],
               "section": entry.get("section") or (anchor.element_id if anchor.element_type == ElementType.SECTION
                                                   else None),
               "sources": len(entry.get("sources", []))}
    return Item(evidence=evidence, content=content, assess=assess, generated=generated, context_only=True,
                key=entry_key(entry))


def entry_key(entry: dict) -> str:
    """The identity of one overview entry: its representation, or its kind and anchor when it has none."""
    return entry.get("representation_id") or f"{entry['kind']}:{entry['anchor']}"


SOURCES_PER_ENTRY = 3  # source ranges a summary entry points the reader at
SPAN_CHARS = EXCERPT_CHARS  # a source range is never longer than what the evidence shows of it
_WORD = re.compile(r"[^\W_]{2,}")


def _spans(element: Element) -> list[dict]:
    """The source ranges of one content element: the element itself, or — a long text element — consecutive
    character spans of at most `SPAN_CHARS`, cut at a line or word end where one is near, so every part of it
    can be read whole as evidence."""
    text = element.text or ""
    if len(text) <= SPAN_CHARS or element.element_type == ElementType.TABLE:
        return [{"element_id": element.element_id, "text": text}]
    spans, start = [], 0
    while start < len(text):
        end = min(len(text), start + SPAN_CHARS)
        if end < len(text):
            cut = max(text.rfind("\n", start, end), text.rfind(" ", start, end))
            end = cut + 1 if cut > start + SPAN_CHARS // 2 else end
        spans.append({"element_id": element.element_id, "char_span": [start, end], "text": text[start:end]})
        start = end
    return spans


def _source(span: dict) -> dict:
    return {key: value for key, value in span.items() if key != "text"}


def overview_entries(models: ModelStore, publication: PublicationStore, scope: RunScope, document_id: str,
                     publication_id: str | None) -> tuple[int, list[dict]] | None:
    """The overview entries of one document as the snapshot shows it, each with the source ranges it points at:
    - the document overview, pointing at the content it carries as it is (short parts no summary was made for);
    - the section summaries in reading order, each pointing at the ranges of its own content that share the most
      words with it;
    - the content no summary covers (a failed call, the call budget, no summarization model at all), when there is
      any, pointing at all of it — so the sources can be read whatever the summaries did;
    - without anything generated, the top-level outline titles first, for orientation.
    None when the document is not in the snapshot."""
    from indexer.search.overview import _content, document_order

    generation = publication.visible_generation(scope.snapshot_id, document_id)
    if generation is None or publication_id is None:
        return None
    generated = publication.representations_of_kinds(publication_id, ["document_overview", "section_summary"])
    elements = document_order(models.list_elements(document_id, generation, limit=100_000).items)
    order = {element.element_id: index for index, element in enumerate(elements)}
    content = [element for element in elements if _content(element)]
    under = _content_under(elements, {element.element_id for element in content})
    taken: set[tuple] = set()
    entries = []
    if not generated:
        overview = models.get_overview(document_id, generation)
        for element_id in overview.outline if overview is not None else []:
            element = next((item for item in elements if item.element_id == element_id), None)
            if element is not None:
                entries.append({"kind": "outline", "representation_id": None, "anchor": element_id,
                                "text": element.text, "sources": []})
    overviews = [item for item in generated if item.kind.value == "document_overview"]
    summaries = sorted((item for item in generated if item.kind.value == "section_summary"),
                       key=lambda item: (order.get(item.element_ids[0], 0), -len(item.element_ids)))
    # What a summary covers is the content its `element_ids` hold (the elements it was made from), never its section
    # as a whole: a part of a section whose summary failed stays uncovered.
    summarized = {element.element_id for item in summaries for element_id in item.element_ids
                  for element in under.get(element_id, [])}
    for item in overviews:
        own = [element_id for element_id in item.element_ids if element_id not in summarized]
        entries.append({"kind": "document_overview", "representation_id": item.representation_id,
                        "anchor": item.element_ids[0], "text": item.text,
                        "sources": _sources(own, "", under, taken, every=True)})
    for item in summaries:
        entries.append({"kind": "section_summary", "representation_id": item.representation_id,
                        "anchor": item.element_ids[0], "section": item.section_element_id, "text": item.text,
                        "sources": _sources(item.element_ids, item.text, under, taken)})
    covered = summarized | {element_id for item in overviews for element_id in item.element_ids}
    uncovered = [element.element_id for element in content if element.element_id not in covered]
    if uncovered:
        entries.append({"kind": "uncovered", "representation_id": None, "anchor": uncovered[0],
                        "text": f"요약에 반영되지 않은 내용: 요소 {len(uncovered)}개",
                        "sources": _sources(uncovered, "", under, taken, every=True)})
    return generation, entries


def _content_under(elements: list[Element], content: set[str]) -> dict[str, list[Element]]:
    """For every element, the content elements it holds (itself when it is content), in reading order."""
    by_id = {element.element_id: element for element in elements}
    found: dict[str, list[Element]] = {}
    for element in elements:
        if element.element_id not in content:
            continue
        found.setdefault(element.element_id, []).append(element)
        parent, seen = by_id.get(element.parent_element_id) if element.parent_element_id else None, set()
        while parent is not None and parent.element_id not in seen:
            seen.add(parent.element_id)
            found.setdefault(parent.element_id, []).append(element)
            parent = by_id.get(parent.parent_element_id) if parent.parent_element_id else None
    return found


def _sources(element_ids: list[str], summary: str, under: dict[str, list[Element]], taken: set[tuple], *,
             every: bool = False) -> list[dict]:
    """The source ranges an entry points at: of the content its elements hold, split into ranges (`_spans`),
    those sharing the most words with its summary (reading order on ties; the leading ones without a summary),
    or all of them (`every`); never a range an earlier entry already points at."""
    candidates, seen = [], set()
    for element_id in element_ids:
        for element in under.get(element_id, []):
            if element.element_id in seen:
                continue
            seen.add(element.element_id)
            for span in _spans(element):
                key = (span["element_id"], tuple(span.get("char_span") or ()))
                if key not in taken:
                    candidates.append((key, span))
    if not every:
        words = set(_WORD.findall(summary.casefold()))
        ranked = sorted(enumerate(candidates), key=lambda pair: (
            -len(words & set(_WORD.findall(pair[1][1]["text"].casefold()))) if words else 0, pair[0]))
        candidates = [candidate for _, candidate in ranked[:SOURCES_PER_ENTRY]]
    taken.update(key for key, _ in candidates)
    return [_source(span) for _, span in candidates]


def read_overview(models: ModelStore, publication: PublicationStore, scope: RunScope, request: ReadInput) -> ToolRun:
    target = [SourceRange(document_id=document_id) for document_id in request.document_ids]
    output, completed, unprocessed = {"documents": []}, [], []
    visible = {row.visibility.document_id: row.publication_id for row in publication.snapshot_documents(scope.snapshot_id)}
    for document_id, entry_range in zip(request.document_ids, target, strict=True):
        scope.check_deadline()
        found = overview_entries(models, publication, scope, document_id, visible.get(document_id))
        if found is None:
            unprocessed.append(entry_range)
            continue
        generation, entries = found
        output["documents"].append({"document_id": document_id, "generation": generation, "entries": entries})
        completed.append(entry_range)
    items = overview_items(models, scope, output)
    outcome = ToolOutcome.OK if items else ToolOutcome.EMPTY
    if not completed:
        raise fail("DOCUMENT_NOT_FOUND", "문서를 찾을 수 없습니다.")
    return ToolRun(outcome, performed(CheckType.OVERVIEW_READ, target=target, completed=completed,
                                      unprocessed=unprocessed, exhaustive=False), output, items)


def overview_items(models: ModelStore, scope: RunScope, output: dict) -> list[Item]:
    """The items of an overview read, rebuilt from its saved output and the stored elements (also on resume)."""
    items = []
    for document in output.get("documents", []):
        for entry in document.get("entries", []):
            item = _overview_entry(models, scope, document["document_id"], document["generation"], entry)
            if item is not None:
                items.append(item)
    return items


# --- elements (beyond 6.4) -------------------------------------------------------------------------------------


def element_items(models: ModelStore, datasets: DatasetAccess, scope: RunScope, refs: list[ElementRef]) -> list[Item]:
    """Each element, or the character span of it a reference names, read whole as evidence of its own (checked
    before provision like a view's element); the evidence keeps the span it shows."""
    items = []
    for ref in refs:
        element = models.get_element(ref.document_id, ref.generation, ref.element_id)
        if element is None:
            continue
        shown = _ranged(element, ref.range, datasets) if ref.range is not None else element
        content = {"text": shown.text if ref.range is not None else shown.text[:EXCERPT_CHARS * 2]}
        structure = _structure(element, datasets)
        if structure and ref.range is None:
            content["structure"] = structure
        evidence = element_evidence(element, scope.snapshot_id, shown.text)
        if ref.range is not None:
            evidence = make_evidence(**{**evidence.model_dump(exclude={"content_hash"}),
                                        "element_ref": element_ref(element).model_copy(update={"range": ref.range})})
        items.append(Item(evidence=evidence, content=content, assess=element_check_items(element, datasets),
                          confidence=element.provenance.confidence, key=_ref_key(ref)))
    return items


def _ref_key(ref: ElementRef) -> str:
    span = ref.range.char_span if ref.range is not None and ref.range.char_span is not None else None
    return f"{ref.document_id}:{ref.element_id}:{span.start}-{span.end}" if span else f"{ref.document_id}:{ref.element_id}"


def read_elements(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
                  request: ReadInput) -> ToolRun:
    refs = list(request.element_refs)
    completed, unprocessed = [], []
    for ref in refs:
        scope.check_deadline()
        visible = publication.visible_generation(scope.snapshot_id, ref.document_id) == ref.generation
        found = visible and models.get_element(ref.document_id, ref.generation, ref.element_id) is not None
        (completed if found else unprocessed).append(ref)
    if not completed:
        raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
    items = element_items(models, datasets, scope, completed)
    outcome = ToolOutcome.PARTIAL if unprocessed else ToolOutcome.OK
    return ToolRun(outcome, performed(CheckType.CONTENT_READ, target=refs, completed=completed,
                                      unprocessed=unprocessed, exhaustive=False),
                   {"elements": [ref.to_contract() for ref in completed]}, items)
