"""`query` (6.5) over `DatasetStore.execute`.

Pre-provision check (4.9, 6.9): the query runs in the dataset store (SQL), and what is checked before provision is
what the result provides — the target element (its text carries the column names), the header cells of the
columns the plan used (`checked_ranges` columns) and the result view itself (value, groups, buckets, returned
rows), as table-value items of the dataset's source unit. The rows behind an aggregate are not read for the check:
a dataset can hold hundreds of thousands of rows, and only the result reaches the answer (user decision,
2026-12-03, replacing the earlier check of every cell the plan read). The result's evidence names the cells it
depends on (`source_ranges`, excerpt: their column names) and `PerformedScope.completed_ranges` records the ranges
actually read (6.1).
"""
import json
import unicodedata
from collections.abc import Callable

from pydantic import ValidationError

from indexer.contract.enums import CheckType, ElementType
from indexer.contract.model import Dataset, Element
from indexer.contract.query import QueryPlan, QueryResult
from indexer.contract.source_units import EvidenceKind
from indexer.contract.tools import ToolOutcome
from indexer.contract.values import ElementRange, ElementRef, SourceRange
from indexer.element_types import default_registry
from indexer.search.service import assessment_item
from indexer.security import AssessmentItem, assessment_value, make_item
from indexer.store.errors import StoreError
from indexer.store.model.coordinates import table_column, table_origin, table_row
from indexer.store.model.interface import DatasetStore, ModelStore
from indexer.store.model.query import dataset_of
from indexer.tools.common import (
    EXCERPT_CHARS,
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    derived_evidence,
    fail,
    make_evidence,
    performed,
    unsupported,
)

VIEW_ROWS = 20
# Warnings after which a successful execution is still not a confirmed complete result (6.5, 7.3, 7.6).
FILTER_VALUE_NOT_FOUND = "filter_value_not_found"  # an empty result whose text condition names no value of its column
SIMILAR_VALUES = 10
UNCONFIRMING_WARNINGS = frozenset({"ambiguous_total_rows", "formula_not_calculated", "degraded_cells_used",
                                   "duplicated_join_values", "mixed_units", FILTER_VALUE_NOT_FOUND})
# Warnings after which a query or calculation result is not a confirmed value at all (a value of an unconfirmed
# unit included): it may be shown as a reference, never confirmed (6.5, 6.8, 9.4).
UNCONFIRMED_RESULT_WARNINGS = UNCONFIRMING_WARNINGS | {"unconfirmed_unit"}


def parse_plan(data: dict) -> QueryPlan:
    try:
        return QueryPlan.model_validate(data)
    except ValidationError as error:
        raise fail("TOOL_INPUT_INVALID", "the query input does not satisfy QueryPlan (6.5): "
                   + validation_reasons(error)) from error


def validation_reasons(error: ValidationError) -> str:
    """Field paths and the schema's reasons, never the input values: what the caller (or a model) must fix."""
    return "; ".join(f"{'.'.join(str(part) for part in item['loc']) or '(root)'}: {item['msg']}"
                     for item in error.errors()[:5])[:500]


def direct_refs(plan: QueryPlan) -> list[ElementRef]:
    return [plan.target, *([plan.join.target] if plan.join is not None else [])]


_REGISTRY = default_registry()
Cells = dict[tuple[int, int], str]  # table (row, column) → stored raw value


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


def dataset_cells(element: Element, dataset: Dataset, datasets: DatasetStore,
                  ranges: list[ElementRef] | None = None, check_deadline: Callable[[], None] = lambda: None
                  ) -> Cells:
    """The stored source cells of a dataset table in table coordinates (`coordinates`, the search rule of
    `dataset_occurrences`): the header cells the element keeps and every row value, limited to `ranges` (`None`:
    all of them). Generated texts (column summaries) are not cells."""
    def wanted(row: int, col: int) -> bool:
        return ranges is None or any(covers(ref.range, row, col) for ref in ranges)

    location = element.source_locations[0]
    origin = table_origin(location.a1_range or dataset.source_location.a1_range)
    found: Cells = header_cells(element, ranges)
    columns = {column.ordinal: column for column in dataset.columns}
    start = 0
    while True:
        check_deadline()
        rows = datasets.list_rows(dataset.dataset_id, start, 1000)
        for row in rows:
            at = table_row(row, origin)
            for ordinal, value in sorted(row.values.items()):
                col = table_column(columns[ordinal], origin) if ordinal in columns else ordinal
                if wanted(at, col):
                    found[(at, col)] = (value.raw if value.raw is not None
                                        else "" if value.value is None else str(value.value))
        if len(rows) < 1000:
            break
        start += len(rows)
    return found


def header_cells(element: Element, ranges: list[ElementRef] | None = None) -> Cells:
    """The header cells a dataset table element keeps (contract 2.5: its `cells` hold the header), limited to
    `ranges` (`None`: all)."""
    extension = _REGISTRY[ElementType.TABLE].extension(element) if element.element_type == ElementType.TABLE else None
    found: Cells = {}
    for cell in (extension.cells if extension else ()):
        if cell.is_header and any(ranges is None or any(covers(ref.range, row, col) for ref in ranges)
                                  for row in range(cell.row, cell.row + cell.row_span)
                                  for col in range(cell.col, cell.col + cell.col_span)):
            found[(cell.row, cell.col)] = cell.value.raw or ""
    return found


def element_check_items(element: Element, datasets: DatasetStore) -> list[AssessmentItem]:
    """The check items of a whole element as provided by a ranked hit or a read view: its `assessment_item` and,
    for a dataset table, its header cells — the column summary that is its text and the column names a view shows
    derive from them (a dataset table is never checked by its generated summary alone). Rows are not provided
    there, so they are not this check's input."""
    items = [assessment_item(element)]
    data = element.extension.data if element.extension and element.element_type == ElementType.TABLE else {}
    if data.get("representation") == "dataset" and data.get("dataset_id"):
        record = datasets.get_dataset(data["dataset_id"])
        if record is None:
            raise unsupported("the dataset is not available")
        items.append(cells_item(element, record.dataset, header_cells(element)))
    return items


def cells_item(element: Element, dataset: Dataset, cells: Cells) -> AssessmentItem:
    """The pre-provision check item of dataset cells (one table-value item of the dataset's source unit)."""
    location = dataset.source_location
    source_range = SourceRange(document_id=element.document_id, source_unit_ids=[location.source_unit_id],
                               source_locations=[location])
    values = [(f"{row},{col}", value) for (row, col), value in sorted(cells.items())]
    return make_item(source_range, EvidenceKind.TABLE_VALUE, assessment_value(EvidenceKind.TABLE_VALUE, cells=values))


def cells_text(cells: Cells) -> str:
    rows: dict[int, list[str]] = {}
    for (row, _), value in sorted(cells.items()):
        rows.setdefault(row, []).append(value)
    return "\n".join(" | ".join(values) for values in rows.values())


def _summary(result: QueryResult, plan: QueryPlan) -> str:
    """The evidence excerpt of a result: its value or range as the amount it means (`TypedValue.amount_text`:
    `value × scale` in the result's unit), the same amount the result's values are compared by."""
    unit, scale = result.unit.unit, result.unit.scale
    if result.value is not None:
        return f"{plan.operation} = {result.value.amount_text(unit, scale)} (matched {result.matched_count})"
    if result.range is not None:
        return (f"range {result.range.min.amount_text(unit, scale)} – {result.range.max.amount_text(unit, scale)}"
                f" (matched {result.matched_count})")
    return f"{plan.operation}: matched {result.matched_count}"


def _view(result: QueryResult, plan: QueryPlan, dataset: Dataset, unmatched: list[dict] | None = None,
          resolved: list[dict] | None = None) -> dict:
    names = {column.ordinal: column.name for column in dataset.columns}
    content: dict = {"operation": plan.operation,
                     # what the value and the groups are of: without them a reader cannot tell what was counted
                     **({"column": plan.column.to_contract()} if plan.column is not None else {}),
                     **({"group_by": plan.group_by.to_contract()} if plan.group_by is not None else {}),
                     "matched_count": result.matched_count,
                     "unit": result.unit.to_contract(), "filters": [rule.to_contract() for rule in plan.filters or ()],
                     "excluded_counts": dict(result.excluded_counts), "missing_count": result.missing_count,
                     "warnings": [str(warning) for warning in result.warnings]}
    if result.value is not None:
        content["value"] = result.value.to_contract()
    if result.range is not None:
        content["range"] = result.range.to_contract()
    if result.groups is not None:
        content["groups"] = [group.to_contract() for group in result.groups[:VIEW_ROWS]]
    if result.buckets is not None:
        content["buckets"] = [bucket.to_contract() for bucket in result.buckets[:VIEW_ROWS]]
    if result.rows is not None:
        content["rows"] = [{"source_row": row.source_row, **{names.get(ordinal, str(ordinal)): value.raw
                                                              for ordinal, value in row.values.items()}}
                           for row in result.rows[:VIEW_ROWS] if hasattr(row, "values")]
    if unmatched:
        content["unmatched_filters"] = unmatched  # conditions naming no value of their column (`_unmatched_filters`)
    if resolved:
        content["resolved_conditions"] = resolved  # requested values queried as the one stored value containing them
    return content


def run_query(models: ModelStore, datasets: DatasetStore, scope: RunScope, tool_call_id: str,
              plan: QueryPlan) -> ToolRun:
    target = plan.target
    element = models.get_element(target.document_id, target.generation, target.element_id)
    if element is None:
        raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
    try:
        dataset_id = dataset_of(element, plan)
        result = datasets.execute(scope.snapshot_id, plan)
    except StoreError as error:
        raise ToolFailure(error.error, unsupported=error.code == "CAPABILITY_UNAVAILABLE") from error
    unmatched = _unmatched_filters(datasets, scope.snapshot_id, plan) if result.matched_count == 0 else []
    resolved: list[dict] = []
    if unmatched and all(len(item["similar_values"]) == 1 for item in unmatched):
        # Each condition names no stored value and exactly one value of its column contains it: query that value
        # (stated in `resolved_conditions`, so the answer names it). Several candidates are never guessed.
        resolved = [{"column": item["column"], "requested": item["value"], "matched_value": item["similar_values"][0],
                     "basis": RESOLVED_BASIS} for item in unmatched]
        try:
            corrected = resolved_plan(plan, resolved)
            result = datasets.execute(scope.snapshot_id, corrected)
            plan, unmatched = corrected, []
        except StoreError:
            resolved = []
    record = datasets.get_dataset(dataset_id)
    dataset = record.dataset
    has_more = result.continuation.has_more
    exhaustive = not has_more and not plan.offset and not result.omitted_count
    whole = [target.model_copy(update={"range": None})]
    conditions = [plan.model_dump_json(exclude_unset=True, exclude={"cursor", "offset", "limit"})]
    done = performed(CheckType.STRUCTURED_QUERY, conditions=conditions, target=whole,
                     completed=list(result.checked_ranges), continuation=result.continuation, exhaustive=exhaustive)
    output = result.to_contract()
    if unmatched:
        output["warnings"] = [*output.get("warnings", []), FILTER_VALUE_NOT_FOUND]
        output["unmatched_filters"] = unmatched
    if resolved:
        output["resolved_conditions"] = resolved
    item = query_item(element, dataset, datasets, scope, tool_call_id, plan, result, unmatched, resolved)
    returned = (result.value is not None or result.range is not None or bool(result.groups)
                or bool(result.buckets) or bool(result.rows))
    if not returned and not has_more:
        return ToolRun(ToolOutcome.EMPTY, done, output, [item])
    return ToolRun(ToolOutcome.OK, done, output, [item])


RESOLVED_BASIS = "no row holds the requested value; this is the only value of the column that contains it"


def resolved_plan(plan: QueryPlan, resolved: list[dict]) -> QueryPlan:
    """The plan with each resolved condition's value replaced by the stored value it was resolved to."""
    mapping = {(json.dumps(item["column"], sort_keys=True), item["requested"]): item["matched_value"]
               for item in resolved}
    filters = []
    for rule in plan.filters or ():
        data = rule.to_contract()
        key = (json.dumps(data["column"], sort_keys=True),
               (rule.value.raw or str(rule.value.value)) if rule.value is not None else None)
        if rule.operator == "eq" and key in mapping:
            data["value"] = {"raw": mapping[key], "value": mapping[key], "value_type": "text"}
        filters.append(data)
    return QueryPlan.model_validate({**plan.to_contract(), "filters": filters})


def _unmatched_filters(datasets: DatasetStore, snapshot_id: str, plan: QueryPlan) -> list[dict]:
    """For an empty result: the text `eq` conditions whose value no row of the column holds, with up to
    `SIMILAR_VALUES` values of the column that contain it (`distribution` + `contains`, run in the store). An
    empty result is then not a confirmed zero — the condition named no value of the column (e.g. "A" where the
    column holds "A(3)") — and the model can correct the condition."""
    found = []
    for rule in plan.filters or ():
        if rule.operator != "eq" or rule.value is None or rule.value.value_type != "text":
            continue
        probe = QueryPlan.model_validate({
            "target": plan.target.to_contract(), "operation": "distribution", "column": rule.column.to_contract(),
            "filters": [{"column": rule.column.to_contract(), "operator": "contains", "value": rule.value.to_contract(),
                         "blanks": "exclude"}], "limit": SIMILAR_VALUES})
        try:
            buckets = datasets.execute(snapshot_id, probe).buckets or []
        except StoreError:
            continue
        values = [str(bucket.value.raw if bucket.value.raw is not None else bucket.value.value) for bucket in buckets]
        operand = _fold(str(rule.value.value))
        if any(_fold(value) == operand for value in values):
            continue  # the value exists: the empty result is a real zero of the combined conditions
        found.append({"column": rule.column.to_contract(), "value": rule.value.raw or str(rule.value.value),
                      "similar_values": values})
    return found


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().lower()


def query_item(element: Element, dataset: Dataset, datasets: DatasetStore, scope: RunScope, tool_call_id: str,
               plan: QueryPlan, result: QueryResult, unmatched: list[dict] | None = None,
               resolved: list[dict] | None = None) -> Item:
    """The result item: checked is what the result provides (`provided_items`); the evidence's inputs are the cells
    the result depends on (`source_ranges`), shown by their column names (no row is read for them)."""
    inputs = []
    for source in result.source_ranges:
        names = cells_text(_headers(element, _columns([source])))
        inputs.append(make_evidence(
            kind="element", document_ids=[element.document_id], element_ref=source, snapshot_id=scope.snapshot_id,
            source_locations=[dataset.source_location], excerpt=names[:EXCERPT_CHARS], values=[],
            provenance=element.provenance, quality_status=element.quality_status))
    values = [value for value in (result.value, *(group.value for group in result.groups or ()),
                                  *(bucket.value for bucket in result.buckets or ())) if value is not None]
    if result.range is not None:
        values += [result.range.min, result.range.max]
    evidence = derived_evidence(
        "query_result", run_id=scope.run_id, tool_call_id=tool_call_id, snapshot_id=scope.snapshot_id,
        inputs=inputs, excerpt=_summary(result, plan), values=values[:50], provenance=element.provenance,
        quality_status=element.quality_status, source_locations=[dataset.source_location],
        query_plan_hash=result.plan_hash, document_ids=[element.document_id])
    return Item(evidence=evidence, content=_view(result, plan, dataset, unmatched, resolved),
                assess=provided_items(element, dataset, plan, result, unmatched, resolved),
                confidence=element.provenance.confidence)


def _columns(ranges: list[ElementRef]) -> set[int] | None:
    """Table columns the ranges name; None when a range spans every column (a row range or a whole element)."""
    columns: set[int] = set()
    for ref in ranges:
        element_range = ref.range
        if element_range is None or element_range.kind != "cell_range":
            return None
        columns.update(range(element_range.cell_range.start_col, element_range.cell_range.end_col + 1))
    return columns


def _headers(element: Element, columns: set[int] | None) -> Cells:
    return {key: value for key, value in header_cells(element).items() if columns is None or key[1] in columns}


def provided_items(element: Element, dataset: Dataset, plan: QueryPlan, result: QueryResult,
                   unmatched: list[dict] | None = None, resolved: list[dict] | None = None) -> list[AssessmentItem]:
    """The pre-provision check items of a query result (module doc): the target element, the header cells of the
    columns the plan used and the result view the answer receives. Built from the result alone, so a stored
    result gives the same items (`query_check_items`)."""
    location = dataset.source_location
    source_range = SourceRange(document_id=element.document_id, source_unit_ids=[location.source_unit_id],
                               source_locations=[location])
    view = json.dumps(_view(result, plan, dataset, unmatched, resolved), ensure_ascii=False, sort_keys=True,
                      default=str)
    items = [assessment_item(element)]
    headers = _headers(element, _columns(list(result.checked_ranges)))
    if headers:
        items.append(cells_item(element, dataset, headers))
    items.append(make_item(source_range, EvidenceKind.TABLE_VALUE, assessment_value(EvidenceKind.TABLE_VALUE,
                                                                                    text=view)))
    return items


def _stored_target(models: ModelStore, datasets: DatasetStore, plan: QueryPlan) -> tuple[Element, Dataset] | None:
    target = plan.target
    element = models.get_element(target.document_id, target.generation, target.element_id)
    if element is None:
        return None
    try:
        record = datasets.get_dataset(dataset_of(element, plan))
    except StoreError:
        return None
    return (element, record.dataset) if record is not None else None


def query_check_items(models: ModelStore, datasets: DatasetStore, plan: QueryPlan, output: dict
                      ) -> list[AssessmentItem] | None:
    """The check items of a saved query result, rebuilt from its immutable output exactly as the first run built
    them (`provided_items`; nothing is executed or read again). `None` when the target element
    or its dataset no longer exists: the result can then not be checked (and is not provided)."""
    found = _stored_target(models, datasets, plan)
    if found is None:
        return None
    element, dataset = found
    resolved = output.get("resolved_conditions")
    return provided_items(element, dataset, resolved_plan(plan, resolved) if resolved else plan,
                          QueryResult.model_validate(output), output.get("unmatched_filters"), resolved)


def stored_item(models: ModelStore, datasets: DatasetStore, scope: RunScope, tool_call_id: str, plan: QueryPlan,
                output: dict) -> Item | None:
    """The item of a saved query result (resume: nothing is executed again); `None` when it cannot be rebuilt."""
    found = _stored_target(models, datasets, plan)
    if found is None:
        return None
    element, dataset = found
    resolved = output.get("resolved_conditions")
    return query_item(element, dataset, datasets, scope, tool_call_id, resolved_plan(plan, resolved) if resolved
                      else plan, QueryResult.model_validate(output), output.get("unmatched_filters"), resolved)
