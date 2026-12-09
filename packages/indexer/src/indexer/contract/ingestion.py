"""Contract 3.1 document processing state, 3.12 lease, 3.13 security assessment and approval, 3.14 control actions."""
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import model_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import (
    Actor,
    DocumentId,
    ElementId,
    Generation,
    RunId,
    SecurityAssessmentId,
    SecurityDecisionId,
)
from indexer.contract.errors import Error
from indexer.contract.model_refs import ModelUsage
from indexer.contract.placeholders import EvidenceKind, RegionStatus
from indexer.contract.values import (
    Completeness,
    ElementRange,
    Fraction,
    Origin,
    Provenance,
    SourceLocation,
    SourceRange,
)

# 3.1 document processing state


class ProcessingPhase(StrEnum):
    UPLOADED = "uploaded"
    INSPECTING = "inspecting"
    ASSESSING_SECURITY = "assessing_security"
    EXTRACTING = "extracting"
    HELD_FOR_REVIEW = "held_for_review"
    BASIC_PUBLISHED = "basic_published"
    REFINING = "refining"
    COMPLETED = "completed"
    FAILED = "failed"
    DELETING = "deleting"
    DELETED = "deleted"


class FailureReason(StrEnum):
    ENCRYPTED = "encrypted"
    DISTRIBUTION_RESTRICTED = "distribution_restricted"
    CORRUPTED = "corrupted"
    UNSUPPORTED_FORMAT = "unsupported_format"
    SIZE_LIMIT_EXCEEDED = "size_limit_exceeded"
    EXTRACTION_LIMIT_EXCEEDED = "extraction_limit_exceeded"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    INTERNAL = "internal"


class UserAction(StrEnum):
    REUPLOAD_DECRYPTED = "reupload_decrypted"
    CONVERT_FORMAT = "convert_format"
    WAIT_FOR_RETRY = "wait_for_retry"
    REVIEW_AND_PUBLISH = "review_and_publish"
    WAIT_FOR_SECURITY_APPROVAL = "wait_for_security_approval"
    RESUME = "resume"
    CONTACT_OPERATOR = "contact_operator"
    NONE = "none"


class DocumentFailure(ContractModel):
    reason: FailureReason
    error: Error
    user_action: UserAction
    retry_scheduled_at: datetime | None = None


class ProcessingPause(ContractModel):
    requested_by: Actor
    requested_at: datetime


class DocumentProcessingState(ContractModel):
    document_id: DocumentId
    phase: ProcessingPhase
    refinement_progress: Fraction | None
    region_status_counts: dict[RegionStatus, int]
    quality_warnings: list[str]
    failure: DocumentFailure | None = None
    pause: ProcessingPause | None
    updated_at: datetime

    @model_validator(mode="after")
    def _failed_has_failure(self):
        if self.phase == ProcessingPhase.FAILED and self.failure is None:
            raise ValueError("failed phase requires failure")
        return self


# 3.12 jobs: the lease shape shared by Job.lease and Run.lease (8.1)


class Lease(ContractModel):
    owner: str
    expires_at: datetime
    fencing_token: int


# 3.13 security assessment and approval


class SecurityClassification(StrEnum):
    GENERAL = "general"
    SENSITIVE = "sensitive"
    UNDETERMINED = "undetermined"


class ApprovalState(StrEnum):
    NOT_EVALUATED = "not_evaluated"
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


# DocumentSecurityState.assessment_state and DocumentStatusView.assessment_state (inline enum in the contract).
AssessmentState = Literal["pending", "running", "succeeded", "failed"]


class SecurityAssessmentTargetItem(ContractModel):
    source_range: SourceRange
    evidence_kind: EvidenceKind
    content_hash: str
    # Which element the item is and which part of it (a table's row block): #61 review R02, implementation fields
    # ahead of the contract text. Elements that share a location (DOCX paragraphs of one file, the summaries of
    # sections on one page) and the parts of one element are separate targets, never replacing each other.
    element_id: ElementId | None = None
    element_range: ElementRange | None = None


class SecurityAssessmentTarget(ContractModel):
    generation: Generation | None
    items: list[SecurityAssessmentTargetItem]


class SecurityAssessmentCriteria(ContractModel):
    base_version: str
    additional_instructions_version: str | None


class SecurityFinding(ContractModel):
    category: str
    reason: str
    source_locations: list[SourceLocation]
    confidence: float | None
    provenance: Provenance

    @model_validator(mode="after")
    def _model_generated(self):
        if self.provenance.origin != Origin.MODEL_GENERATED:
            raise ValueError("security finding provenance origin must be model_generated")
        return self


class SecurityAssessment(ContractModel):
    assessment_id: SecurityAssessmentId
    document_id: DocumentId
    trigger: Literal["upload", "reprocess", "query", "direct_read"]
    target: SecurityAssessmentTarget
    execution_status: Literal["succeeded", "failed"]
    classification: SecurityClassification | None
    provenance: Provenance
    findings: list[SecurityFinding]
    criteria: SecurityAssessmentCriteria
    model: ModelUsage | None
    error: Error | None = None
    previous_assessment_id: SecurityAssessmentId | None = None
    run_id: RunId | None = None
    requested_by: Actor
    assessed_at: datetime

    @model_validator(mode="after")
    def _status_rules(self):
        if self.execution_status == "failed" and (self.classification is not None or self.error is None):
            raise ValueError("failed assessment requires error and null classification")
        if self.trigger == "upload" and self.target.generation is not None:
            raise ValueError("upload assessment target generation must be null")
        return self


class DocumentSecurityState(ContractModel):
    classification: SecurityClassification | None
    assessment_coverage: Completeness
    assessment_state: AssessmentState
    latest_assessment_id: SecurityAssessmentId | None
    approval_state: ApprovalState
    approval_basis_assessment_ids: list[SecurityAssessmentId]
    state_version: int
    updated_at: datetime


class SecurityDecision(ContractModel):
    decision_id: SecurityDecisionId
    document_id: DocumentId
    assessment_ids: list[SecurityAssessmentId]
    expected_state_version: int
    decision: Literal["approved", "rejected"]
    reason: str
    decided_by: Actor
    decided_at: datetime


class SecurityAssessmentSettings(ContractModel):
    base_instructions_version: str
    additional_instructions: str | None
    additional_instructions_version: str | None
    updated_by: Actor
    updated_at: datetime


# 3.14 ingestion control


class DocumentControlAction(StrEnum):
    CANCEL = "cancel"
    PAUSE = "pause"
    RESUME = "resume"
    RETRY = "retry"
