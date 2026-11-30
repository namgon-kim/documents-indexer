"""`query` (6.5) over `DatasetStore.execute`.

Pre-provision check of the inputs (6.9, plan A-01 구조 질의의 입력 경계): a result is derived from every row
of the target dataset (filters, groups and aggregates read them all), so the item checked before provision is the
dataset's stored row content as one table-value item of the dataset's source unit, besides the target element.
A result is never released on the strength of its own value alone.
"""
from pydantic import ValidationError

from indexer.contract.enums import CheckType
from indexer.contract.model import Dataset, Element
from indexer.contract.query import QueryPlan, QueryResult
from indexer.contract.source_units import EvidenceKind
from indexer.contract.tools import ToolOutcome
from indexer.contract.values import ElementRef, SourceRange
from indexer.search.service import assessment_item
from indexer.security import AssessmentItem, assessment_value, make_item
from indexer.store.errors import StoreError
from indexer.store.model.interface import DatasetStore, ModelStore
from indexer.store.model.query import dataset_of
from indexer.tools.common import (
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    derived_evidence,
    element_evidence,
    fail,
    performed,
)

VIEW_ROWS = 20
# Warnings after which a successful execution is still not a confirmed complete result (6.5, 7.3, 7.6).
UNCONFIRMING_WARNINGS = frozenset({"ambiguous_total_rows", "formula_not_calculated", "degraded_cells_used",
                                   "duplicated_join_values", "mixed_units"})


def parse_plan(data: dict) -> QueryPlan:
    try:
        return QueryPlan.model_validate(data)
    except ValidationError as error:
        raise fail("TOOL_INPUT_INVALID", "the query input does not satisfy QueryPlan (6.5)") from error


def direct_refs(plan: QueryPlan) -> list[ElementRef]:
    return [plan.target, *([plan.join.target] if plan.join is not None else [])]


def dataset_item(element: Element, dataset: Dataset, datasets: DatasetStore) -> AssessmentItem:
    location = dataset.source_location
    cells: list[tuple[str, str]] = []
    start = 0
    while True:
        rows = datasets.list_rows(dataset.dataset_id, start, 1000)
        for row in rows:
            cells += [(f"{row.source_row},{ordinal}", value.raw or "") for ordinal, value in sorted(row.values.items())]
        if len(rows) < 1000:
            break
        start += len(rows)
    source_range = SourceRange(document_id=element.document_id, source_unit_ids=[location.source_unit_id],
                               source_locations=[location])
    return make_item(source_range, EvidenceKind.TABLE_VALUE, assessment_value(EvidenceKind.TABLE_VALUE, cells=cells))


def _summary(result: QueryResult, plan: QueryPlan) -> str:
    unit = result.unit.unit or ""
    if result.value is not None:
        return f"{plan.operation} = {result.value.value} {unit}".strip() + f" (matched {result.matched_count})"
    if result.range is not None:
        return f"range {result.range.min.value} – {result.range.max.value} (matched {result.matched_count})"
    return f"{plan.operation}: matched {result.matched_count}"


def _view(result: QueryResult, plan: QueryPlan, dataset: Dataset) -> dict:
    names = {column.ordinal: column.name for column in dataset.columns}
    content: dict = {"operation": plan.operation, "matched_count": result.matched_count,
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
    record = datasets.get_dataset(dataset_id)
    dataset = record.dataset
    has_more = result.continuation.has_more
    exhaustive = not has_more and not plan.offset and not result.omitted_count
    whole = [target.model_copy(update={"range": None})]
    conditions = [plan.model_dump_json(exclude_unset=True, exclude={"cursor", "offset", "limit"})]
    done = performed(CheckType.STRUCTURED_QUERY, conditions=conditions, target=whole, completed=whole,
                     continuation=result.continuation, exhaustive=exhaustive)
    item = query_item(element, dataset, datasets, scope, tool_call_id, plan, result)
    returned = (result.value is not None or result.range is not None or bool(result.groups)
                or bool(result.buckets) or bool(result.rows))
    if not returned and not has_more:
        return ToolRun(ToolOutcome.EMPTY, done, result.to_contract(), [item])
    return ToolRun(ToolOutcome.OK, done, result.to_contract(), [item])


def query_item(element: Element, dataset: Dataset, datasets: DatasetStore, scope: RunScope, tool_call_id: str,
               plan: QueryPlan, result: QueryResult) -> Item:
    source = element_evidence(element, scope.snapshot_id, element.text)
    values = [value for value in (result.value, *(group.value for group in result.groups or ()),
                                  *(bucket.value for bucket in result.buckets or ())) if value is not None]
    if result.range is not None:
        values += [result.range.min, result.range.max]
    evidence = derived_evidence(
        "query_result", run_id=scope.run_id, tool_call_id=tool_call_id, snapshot_id=scope.snapshot_id,
        inputs=[source], excerpt=_summary(result, plan), values=values[:50], provenance=element.provenance,
        quality_status=element.quality_status, source_locations=[dataset.source_location],
        query_plan_hash=result.plan_hash)
    return Item(evidence=evidence, content=_view(result, plan, dataset),
                assess=[assessment_item(element), dataset_item(element, dataset, datasets)],
                confidence=element.provenance.confidence)


def stored_item(models: ModelStore, datasets: DatasetStore, scope: RunScope, tool_call_id: str, plan: QueryPlan,
                output: dict) -> Item | None:
    """The item of a saved query result (resume: nothing is executed again)."""
    target = plan.target
    element = models.get_element(target.document_id, target.generation, target.element_id)
    if element is None:
        return None
    record = datasets.get_dataset(dataset_of(element, plan))
    if record is None:
        return None
    return query_item(element, record.dataset, datasets, scope, tool_call_id, plan, QueryResult.model_validate(output))
