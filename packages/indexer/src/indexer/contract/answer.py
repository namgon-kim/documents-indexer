"""Contract 9 answers (9.1 answer, 9.3 citations, 9.4 claims) and 7.8 conversation turns."""
from datetime import datetime
from enum import StrEnum
from typing import Literal

from indexer.contract.agent import Condition, ConditionKind, GoalVerdict, RequirementCoverage
from indexer.contract.base import ContractModel
from indexer.contract.common import (
    CitationId,
    ClaimId,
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
from indexer.contract.runs import StopReason
from indexer.contract.values import CharSpan, CheckedRange, CoverageGapReason, ElementRef, EvidenceRef


class AnswerStatus(StrEnum):
    ANSWERED = "answered"
    PARTIAL = "partial"
    NOT_FOUND = "not_found"
    AMBIGUOUS = "ambiguous"
    CONFLICTING = "conflicting"
    OUT_OF_SCOPE = "out_of_scope"
    INDETERMINATE = "indeterminate"


class ClaimSupport(StrEnum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    CONFLICTING = "conflicting"
    UNVERIFIABLE = "unverifiable"
    UNCHECKED = "unchecked"


class CitationDisplay(ContractModel):
    document_title: str | None
    location_label: str


class Citation(ContractModel):
    citation_id: CitationId
    number: int
    evidence_ref: EvidenceRef
    display: CitationDisplay
    region_image_available: bool


class DerivedFrom(ContractModel):
    run_id: RunId
    tool_call_id: ToolCallId


class Claim(ContractModel):
    claim_id: ClaimId
    text: str
    goal_id: GoalId
    citation_numbers: list[int]
    dependency_document_ids: list[DocumentId] | None = None
    dependency_evidence_ids: list[EvidenceId] | None = None
    support: ClaimSupport
    derived_from: DerivedFrom | None = None
    body_spans: list[CharSpan]


class AnswerStep(ContractModel):
    goal_id: GoalId
    claim_ids: list[ClaimId]


class GoalOutcome(ContractModel):
    goal_id: GoalId
    statement: str
    verdict: GoalVerdict
    missing: list[str]
    fact_check_verdict: Literal["consistent", "inconsistent", "indeterminate"] | None = None


class ClarificationCandidate(ContractModel):
    label: str
    condition_kind: ConditionKind
    evidence_ids: list[EvidenceId]


class Clarification(ContractModel):
    goal_id: GoalId
    question: str
    candidates: list[ClarificationCandidate]


class UnconfirmedRange(ContractModel):
    range: CheckedRange
    reason: CoverageGapReason


class AppliedCheck(ContractModel):
    check_type: CheckType
    state: str
    terms: list[str]


class CoverageReport(ContractModel):
    requirement_id: RequirementId
    coverage: RequirementCoverage
    checked_ranges: list[CheckedRange]
    unconfirmed: list[UnconfirmedRange]
    checks: list[AppliedCheck]
    not_found_in_checked_range: bool


class Answer(ContractModel):
    run_id: RunId
    answer_status: AnswerStatus
    body: str
    citations: list[Citation]
    claims: list[Claim]
    steps: list[AnswerStep] | None = None
    goals: list[GoalOutcome]
    coverage: list[CoverageReport]
    clarifications: list[Clarification]
    stop_reason: StopReason
    snapshot_id: SnapshotId
    completed_at: datetime


# 7.8


class TurnFocus(ContractModel):
    entity_ids: list[EntityId]
    element_refs: list[ElementRef]
    conditions: list[Condition]


class ConversationTurn(ContractModel):
    run_id: RunId
    question: str
    answer_status: AnswerStatus | None
    focus: TurnFocus
    clarifications: list[Clarification]
    citations: list[CitationId]
