"""Contract 7 Agent state (7.2 goals, 7.3 evidence requirements, 7.4 checks, 7.5 evidence items, 7.6 coverage,
7.7 the evidence ledger) and 8.3–8.4 actions and assist requests. `CheckType` lives in `enums` (it is also the
`PerformedScope.method` of 6.1 and the `EvidenceCheckResult.method` of 1.2)."""
from enum import StrEnum
from typing import Any, Literal

from pydantic import model_validator

from indexer.contract.base import ContractModel
from indexer.contract.capabilities import SearchChannelState
from indexer.contract.common import (
    ActionId,
    CheckId,
    DocumentId,
    EntityId,
    EvidenceId,
    GoalId,
    RequirementId,
    RunId,
    SnapshotId,
    ToolCallId,
)
from indexer.contract.enums import CheckType
from indexer.contract.model_refs import ModelUsage
from indexer.contract.runs import ExecutionLimits
from indexer.contract.source_units import EvidenceKind
from indexer.contract.tools import PerformedScope, ToolName
from indexer.contract.values import (
    CheckedRange,
    Completeness,
    ElementRef,
    EvidenceRef,
    SourceRange,
    TypedValue,
)

# 7.2 goals


class GoalType(StrEnum):
    LOOKUP = "lookup"
    ENUMERATION = "enumeration"
    AGGREGATION = "aggregation"
    COMPARISON = "comparison"
    MULTI_HOP = "multi_hop"
    DIAGRAM_EXPLANATION = "diagram_explanation"
    SUMMARY = "summary"
    ABSENCE_PROOF = "absence_proof"
    POINT_IN_TIME = "point_in_time"
    VERSION_COMPARISON = "version_comparison"
    PROCEDURE = "procedure"
    LOCATION = "location"
    FACT_CHECK = "fact_check"
    EXTRACTION = "extraction"
    OUT_OF_SCOPE = "out_of_scope"


ConditionKind = Literal["document", "section", "period", "unit", "validity", "target_set", "value", "other"]


class Condition(ContractModel):
    condition_id: str
    kind: ConditionKind
    value: str
    origin: Literal["user_explicit", "inferred"]
    confirmed: bool


class GoalVerdict(StrEnum):
    PENDING = "pending"
    SATISFIED = "satisfied"
    INSUFFICIENT = "insufficient"
    AMBIGUOUS = "ambiguous"
    CONFLICTING = "conflicting"
    UNSUPPORTED = "unsupported"
    NOT_FOUND = "not_found"
    OUT_OF_SCOPE = "out_of_scope"


# Verdicts that end the search for a goal (8.5 `goals_resolved`).
TERMINAL_VERDICTS = frozenset({GoalVerdict.SATISFIED, GoalVerdict.NOT_FOUND, GoalVerdict.AMBIGUOUS,
                               GoalVerdict.CONFLICTING, GoalVerdict.UNSUPPORTED, GoalVerdict.OUT_OF_SCOPE})


class GoalCandidate(ContractModel):
    description: str
    element_refs: list[ElementRef]
    entity_ids: list[EntityId]


class ResultRef(ContractModel):
    run_id: RunId
    tool_call_id: ToolCallId


class GoalOutput(ContractModel):
    key: str
    values: list[TypedValue]
    element_refs: list[ElementRef]
    entity_ids: list[EntityId]
    evidence_ids: list[EvidenceId]
    document_ids: list[DocumentId]
    result_ref: ResultRef | None = None


class GoalChange(ContractModel):
    state_version: int
    change: str
    reason: str
    affected_goal_ids: list[GoalId]


class Goal(ContractModel):
    goal_id: GoalId
    parent_goal_id: GoalId | None
    goal_type: GoalType
    required: bool
    statement: str
    conditions: list[Condition]
    depends_on: list[GoalId]
    candidates: list[GoalCandidate]
    verdict: GoalVerdict
    verdict_reason: str | None = None
    outputs: list[GoalOutput]
    history: list[GoalChange]

    @model_validator(mode="after")
    def _top_level_required(self):
        if self.parent_goal_id is None and not self.required:
            raise ValueError("a top-level goal is always required (7.2)")
        return self


# 7.6 coverage


class RequirementCoverage(ContractModel):
    scope: Completeness
    source_processing: Completeness
    execution: Completeness


class SourceExclusion(ContractModel):
    range: SourceRange
    reason: str


class RelevantSource(ContractModel):
    ranges: list[SourceRange]
    evidence_kinds: list[EvidenceKind]
    required_properties: list[str]
    exclusions: list[SourceExclusion]


# 7.3 evidence requirements


class RequirementStatus(StrEnum):
    SATISFIED = "satisfied"
    PARTIAL = "partial"
    UNCONFIRMED = "unconfirmed"
    CONFLICTING = "conflicting"
    UNSUPPORTED = "unsupported"


class EvidenceRequirement(ContractModel):
    requirement_id: RequirementId
    goal_id: GoalId
    statement: str
    strictness: Literal["standard", "strict"]
    status: RequirementStatus
    coverage: RequirementCoverage
    relevant_source: RelevantSource | None
    check_ids: list[CheckId]
    evidence_ids: list[EvidenceId]
    counter_evidence_ids: list[EvidenceId]
    depends_on: list[RequirementId]


# 7.4 checks


class CheckState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    AWAITING_CONTINUATION = "awaiting_continuation"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"
    EXHAUSTED = "exhausted"
    SUBSTITUTED = "substituted"


# 7.4 전이. `pending` is also reachable from the finished states when the target, conditions or range change.
CHECK_TRANSITIONS: dict[CheckState, frozenset[CheckState]] = {
    CheckState.PENDING: frozenset({CheckState.RUNNING, CheckState.SUBSTITUTED}),
    CheckState.RUNNING: frozenset({CheckState.COMPLETED, CheckState.AWAITING_CONTINUATION, CheckState.FAILED,
                                   CheckState.UNSUPPORTED, CheckState.EXHAUSTED}),
    CheckState.AWAITING_CONTINUATION: frozenset({CheckState.RUNNING}),
    CheckState.FAILED: frozenset({CheckState.RUNNING, CheckState.SUBSTITUTED, CheckState.PENDING}),
    CheckState.UNSUPPORTED: frozenset({CheckState.SUBSTITUTED, CheckState.PENDING}),
    CheckState.EXHAUSTED: frozenset({CheckState.SUBSTITUTED, CheckState.PENDING}),
    CheckState.COMPLETED: frozenset({CheckState.PENDING}),
    CheckState.SUBSTITUTED: frozenset({CheckState.PENDING}),
}


class CheckInput(ContractModel):
    from_goal: GoalId
    output_key: str
    output_field: Literal["values", "element_refs", "entity_ids", "result_ref"]
    output_index: int | None = None
    input_field: str


class CheckParameters(ContractModel):
    terms: list[str] | None = None
    expansion_terms: list[str] | None = None
    scope: list[CheckedRange] | None = None
    conditions: list[str] | None = None
    channels: list[SearchChannelState] | None = None
    tool_input: dict[str, Any] | None = None
    inputs: list[CheckInput] | None = None


class Check(ContractModel):
    check_id: CheckId
    requirement_id: RequirementId
    check_type: CheckType
    sequence: int
    necessity: Literal["required", "not_applicable"]
    not_applicable_reason: str | None = None
    parameters: CheckParameters
    state: CheckState
    substitutes_check_id: CheckId | None = None
    tool_call_ids: list[ToolCallId]
    performed: PerformedScope | None

    @model_validator(mode="after")
    def _reason(self):
        if self.necessity == "not_applicable" and not self.not_applicable_reason:
            raise ValueError("a not_applicable check states its reason (7.4)")
        return self


# 7.5 evidence items


class Stance(StrEnum):
    SUPPORTS = "supports"
    REFUTES = "refutes"
    CONTEXT = "context"
    IRRELEVANT = "irrelevant"


class EvidenceAssessment(ContractModel):
    requirement_id: RequirementId
    stance: Stance
    judged_by: Literal["code", "model"]
    reason: str | None = None
    superseded_by: EvidenceId | None = None


class EvidenceItem(ContractModel):
    evidence_id: EvidenceId
    evidence_ref: EvidenceRef
    tool_call_id: ToolCallId | None = None
    assessments: list[EvidenceAssessment]


# 8.3 actions


class Action(ContractModel):
    action_id: ActionId
    check_ids: list[CheckId]
    tool: ToolName | Literal["internal"]
    internal_kind: Literal["scope_resolution", "state_judgment", "model_judgment"] | None = None
    input: dict[str, Any]
    fingerprint: str
    selected_by: Literal["rule", "model"]
    rule_id: str | None = None
    batch_id: str
    status: Literal["planned", "running", "succeeded", "failed", "cancelled"]
    attempt_count: int
    tool_call_id: ToolCallId | None
    progress: bool | None
    model_usages: list[ModelUsage]

    @model_validator(mode="after")
    def _check(self):
        if not self.check_ids:
            raise ValueError("an action serves at least one check (8.3)")
        if (self.tool == "internal") != (self.internal_kind is not None):
            raise ValueError("internal_kind is set exactly for internal actions")
        if self.selected_by == "rule" and not self.rule_id:
            raise ValueError("a rule-selected action names its rule (8.4)")
        return self


# 7.7 the evidence ledger


class EvidenceLedger(ContractModel):
    run_id: RunId
    state_version: int
    snapshot_id: SnapshotId
    goals: list[Goal]
    requirements: list[EvidenceRequirement]
    checks: list[Check]
    evidence: list[EvidenceItem]
    actions: list[Action]
    # Beyond the 7.7 table: documents excluded during this run (deleted or failing the document-side access
    # judgment, 4.4 우선 규칙·7.6). Only grows; a resumed run keeps it, so an excluded document is never added back.
    excluded_document_ids: list[DocumentId]


# 8.4 assist


AssistReason = Literal["semantic_resolution", "no_applicable_rule", "ambiguous_candidates", "new_search_terms",
                       "candidate_judgment", "plan_adjustment"]


class AssistRequest(ContractModel):
    reason: AssistReason
    goal_ids: list[GoalId]
    requirement_ids: list[RequirementId]
    evidence_ids: list[EvidenceId]
    allowed_tools: list[ToolName]
    remaining: ExecutionLimits


class AssistJudgment(ContractModel):
    evidence_id: EvidenceId
    requirement_id: RequirementId
    stance: Stance
    reason: str


class ProposedAction(ContractModel):
    check_id: CheckId
    tool: ToolName
    input: dict[str, Any]


class ProposedRequirement(ContractModel):
    goal_id: GoalId
    statement: str
    strictness: Literal["standard", "strict"]


class PlanChanges(ContractModel):
    reason: str
    affected_goal_ids: list[GoalId]
    goals: list[dict[str, Any]]
    requirements: list[dict[str, Any]]
    checks: list[dict[str, Any]]


class AssistResponse(ContractModel):
    judgments: list[AssistJudgment]
    proposed_actions: list[ProposedAction]
    proposed_requirements: list[ProposedRequirement]
    proposed_terms: list[str]
    plan_changes: PlanChanges | None = None
