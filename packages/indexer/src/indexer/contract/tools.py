"""Contract 6 tools: 6.1 common call and result, 6.2 the model view, 6.3–6.8 tool inputs and outputs.

`search` takes `SearchRequest` (5.3) without `snapshot_id`·`request_context` and returns `SearchResponse` (5.4);
`query` takes `TableQuery` and returns `TableQueryResult` (6.5, `contract.query`). The other inputs and outputs are here.
"""
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, model_validator

from indexer.contract.base import ContractModel
from indexer.contract.capabilities import ElementCapabilities, RepresentationKind, SearchChannel
from indexer.contract.common import (
    ActionId,
    DocumentId,
    EntityId,
    EvidenceId,
    RequestContext,
    RunId,
    SnapshotId,
    ToolCallId,
)
from indexer.contract.enums import CheckType, RelationLayer, RelationType
from indexer.contract.errors import Error
from indexer.contract.model import Element, Mention, RelationEndpoint
from indexer.contract.search import ExactMatchCondition, SearchFilter
from indexer.contract.values import (
    CheckedRange,
    Completeness,
    Continuation,
    ElementRef,
    EvidenceRef,
    Origin,
    QualityStatus,
    SourceRange,
    TypedValue,
)

# 6.1


class FilterOperator(StrEnum):
    EQ = "eq"
    NE = "ne"
    LT = "lt"
    LTE = "lte"
    GT = "gt"
    GTE = "gte"
    CONTAINS = "contains"
    IS_BLANK = "is_blank"
    NOT_BLANK = "not_blank"


class TargetUnit(ContractModel):
    unit: str
    scale: Annotated[Decimal, Field(gt=0)]


class ToolName(StrEnum):
    SEARCH = "search"
    READ = "read"
    QUERY = "query"
    LOOKUP_ENTITY = "lookup_entity"
    GET_RELATIONS = "get_relations"
    CALCULATE = "calculate"


class ToolOutcome(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    PARTIAL = "partial"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


class ToolCall(ContractModel):
    tool_call_id: ToolCallId
    run_id: RunId
    tool: ToolName
    snapshot_id: SnapshotId
    request_context: RequestContext
    action_id: ActionId | None = None
    input: dict[str, Any]
    deadline_ms: Annotated[int, Field(ge=0)]


class PerformedScope(ContractModel):
    method: CheckType
    exhaustive: bool
    conditions: list[str]
    target_ranges: list[CheckedRange]
    completed_ranges: list[CheckedRange]
    unprocessed_ranges: list[CheckedRange]
    continuation: Continuation


class ToolResult(ContractModel):
    tool_call_id: ToolCallId
    tool: ToolName
    outcome: ToolOutcome
    error: Error | None = None
    performed: PerformedScope
    output: dict[str, Any] | None = None
    elapsed_ms: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _outcome_rules(self):
        """6.1 결과 상태별 규칙."""
        if self.outcome in (ToolOutcome.ERROR, ToolOutcome.UNSUPPORTED) and self.error is None:
            raise ValueError(f"{self.outcome} carries its error")
        if self.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL) and self.output is None:
            raise ValueError(f"{self.outcome} carries its output")
        if self.outcome in (ToolOutcome.ERROR, ToolOutcome.UNSUPPORTED) and self.output is not None:
            raise ValueError(f"{self.outcome} has no output")
        if self.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY) and self.error is not None:
            raise ValueError(f"{self.outcome} has no error")
        if self.outcome == ToolOutcome.UNSUPPORTED and (self.performed.completed_ranges
                                                         or self.performed.exhaustive):
            raise ValueError("an unsupported call performed nothing")
        if self.outcome == ToolOutcome.EMPTY and (self.performed.unprocessed_ranges
                                                   or self.performed.continuation.has_more):
            raise ValueError("empty means no unprocessed range and nothing more to return")
        return self


# 6.2


class ModelViewPerformed(ContractModel):
    method: CheckType
    exhaustive: bool
    has_more: bool
    unprocessed: bool


class ModelViewItem(ContractModel):
    item_ref: str
    element_refs: list[ElementRef]
    origin: Origin
    confidence: float | None
    quality_status: QualityStatus
    generated: bool
    content: dict[str, Any]


class ModelView(ContractModel):
    tool_call_id: ToolCallId
    tool: ToolName
    outcome: ToolOutcome
    performed: ModelViewPerformed
    summary: str
    items: list[ModelViewItem]
    truncated: bool


# 6.3 search input: SearchRequest (5.3) without snapshot_id and request_context.


class SearchInput(ContractModel):
    mode: Literal["ranked", "exact_match"]
    query: Annotated[str, Field(min_length=1, max_length=2000)] | None = None
    exact_conditions: Annotated[list[ExactMatchCondition], Field(min_length=1)] | None = None
    filter: SearchFilter | None = None
    representation_kinds: list[RepresentationKind] | None = None
    channels: list[SearchChannel] | None = None
    embedding_model_ids: list[str] | None = None
    rerank: bool | None = None
    limit: Annotated[int, Field(ge=1)]
    cursor: str | None = None
    result_unit: Literal["document", "element", "occurrence"] | None = None


# 6.4 read


class ValueCondition(ContractModel):
    field: Annotated[str, Field(min_length=1)]
    operator: FilterOperator
    value: TypedValue


class ReadContext(ContractModel):
    before: Annotated[int, Field(ge=0, le=20)]
    after: Annotated[int, Field(ge=0, le=20)]


OVERVIEW_DOCUMENTS = 5  # documents one overview read covers
ELEMENT_READ_MAX = 40   # elements one `elements` read returns


class ReadInput(ContractModel):
    # `overview` (beyond 6.4): the generated document overview and section summaries of `document_ids` in the
    # snapshot, or their top-level outline when none was generated. Generated text is context, never evidence.
    # `elements` (beyond 6.4): several stored elements read whole, each as evidence (the sources an overview entry
    # points at, read directly instead of searched for).
    mode: Literal["view", "scan", "overview", "elements"]
    document_ids: Annotated[list[DocumentId], Field(min_length=1, max_length=OVERVIEW_DOCUMENTS)] | None = None
    element_refs: Annotated[list[ElementRef], Field(min_length=1, max_length=ELEMENT_READ_MAX)] | None = None
    element_ref: ElementRef | None = None
    context: ReadContext | None = None
    scan_scope: Annotated[list[Annotated[ElementRef | SourceRange, Field(union_mode="left_to_right")]],
                          Field(min_length=1)] | None = None
    scan_conditions: Annotated[list[Annotated[ExactMatchCondition | ValueCondition,
                                              Field(union_mode="left_to_right")]], Field(min_length=1)] | None = None
    cursor: str | None = None

    @model_validator(mode="after")
    def _mode_fields(self):
        if self.mode == "view" and self.element_ref is None:
            raise ValueError("view needs element_ref (6.4)")
        if self.mode == "scan" and (not self.scan_scope or not self.scan_conditions):
            raise ValueError("scan needs scan_scope and scan_conditions (6.4)")
        if self.mode == "overview" and not self.document_ids:
            raise ValueError("overview needs document_ids")
        if self.mode == "elements" and not self.element_refs:
            raise ValueError("elements needs element_refs")
        return self


class ReadView(ContractModel):
    element: Element
    context_elements: list[Element] | None = None
    capabilities: ElementCapabilities
    region_image_available: bool
    continuation: Continuation


class ScanMatch(ContractModel):
    element_ref: ElementRef
    matched_condition: Annotated[int, Field(ge=0)]
    excerpt: str


# 6.6 lookup_entity


class LookupEntityInput(ContractModel):
    mode: Literal["resolve", "occurrences"]
    name: str | None = None
    identifier: str | None = None
    entity_id: EntityId | None = None
    entity_kind: str | None = None
    filter: SearchFilter | None = None
    cursor: str | None = None

    @model_validator(mode="after")
    def _mode_fields(self):
        if self.mode == "resolve" and (self.name is None) == (self.identifier is None):
            raise ValueError("resolve takes one of name and identifier (6.6)")
        if self.mode == "occurrences" and self.entity_id is None:
            raise ValueError("occurrences needs entity_id (6.6)")
        return self


class EntityCandidate(ContractModel):
    entity_id: EntityId
    canonical_name: str
    entity_kind: str
    match_basis: Literal["identifier", "canonical_name", "alias"]
    confidence: float | None


class EntityOccurrences(ContractModel):
    mentions: list[Mention]
    continuation: Continuation
    coverage: Completeness


# 6.7 get_relations


class GetRelationsInput(ContractModel):
    from_: RelationEndpoint = Field(alias="from")
    relation_types: list[RelationType] | None = None
    layers: list[RelationLayer] | None = None
    direction: Literal["outgoing", "incoming", "both"]
    cursor: str | None = None

    model_config = ConfigDict(**ContractModel.model_config, populate_by_name=True)

    def to_contract(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_unset=True, by_alias=True)


# 6.8 calculate


class EvidenceSource(ContractModel):
    evidence_id: EvidenceId
    value_index: Annotated[int, Field(ge=0)] | None = None


class QueryResultRef(ContractModel):
    run_id: RunId
    tool_call_id: ToolCallId


class QueryResultSource(ContractModel):
    """A cell of a query result (design table-datasets §12): `row` of the returned rows (0-based) and the result
    column's name (`None`: the result's only numeric column)."""
    query_result: QueryResultRef
    row: Annotated[int, Field(ge=0)] = 0
    column: str | None = None


class QuestionLiteralSource(ContractModel):
    question_literal: Annotated[str, Field(min_length=1, max_length=100)]


OperandSource = Annotated[EvidenceSource | QueryResultSource | QuestionLiteralSource,
                          Field(union_mode="left_to_right")]


class Operand(ContractModel):
    source: OperandSource
    value: TypedValue | None = None


class Rounding(ContractModel):
    mode: Literal["half_up", "half_even", "down"]
    digits: Annotated[int, Field(ge=0, le=12)]


CalculateOperation = Literal["add", "subtract", "multiply", "divide", "sum", "average", "min", "max", "difference",
                             "ratio", "percent_change", "round", "convert_unit"]


class CalculateInput(ContractModel):
    operation: CalculateOperation
    operands: Annotated[list[Operand], Field(min_length=1, max_length=100)]
    rounding: Rounding | None = None
    target_unit: TargetUnit | None = None


class CalculatedOperand(ContractModel):
    source: OperandSource
    value: TypedValue
    origin: Literal["document", "question"]


class CalculateOutput(ContractModel):
    result: TypedValue
    expression: str
    operands: list[CalculatedOperand]
    evidence: EvidenceRef
    warnings: list[str]

