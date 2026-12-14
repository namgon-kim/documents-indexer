"""Contract 3.1 document processing state, 3.12 lease, 3.13 security assessment and approval, 3.14 control actions."""
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import model_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import (
    Actor,
    DocumentId,
    Generation,
    RunId,
    SecurityAssessmentId,
    SecurityDecisionId,
)
from indexer.contract.errors import Error
from indexer.contract.model_refs import ModelUsage
from indexer.contract.placeholders import EvidenceKind, RegionStatus
from indexer.contract.values import (
    AssessmentSubject,
    Completeness,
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
# `skipped`: the `disabled` mode left the document unassessed (never a completed assessment, #51).
AssessmentState = Literal["pending", "running", "succeeded", "failed", "skipped"]


class SecurityAssessmentMode(StrEnum):
    """How documents are assessed (contract 3.13, #51): not at all (`disabled`, a skipped record), once per document
    version before publication (`document`, the default) or per element with checks before provision (`content`,
    reserved: the contract names it, settings refuse it until it is implemented)."""
    DISABLED = "disabled"
    DOCUMENT = "document"
    CONTENT = "content"


class SecurityAssessmentTargetItem(ContractModel):
    source_range: SourceRange
    evidence_kind: EvidenceKind
    content_hash: str
    # Which logical target the item is (`AssessmentSubject`, #61 review R02-1; implementation field ahead of the
    # contract text): none only for an item that is its range as a whole (nothing readable at upload).
    subject: AssessmentSubject | None = None


class SecurityAssessmentTarget(ContractModel):
    generation: Generation | None
    items: list[SecurityAssessmentTargetItem]
    # the source a `document`-mode assessment judged (#51): its reuse key. `Document.file.sha256`, followed by `+` and
    # the fingerprint of the declared reading of a text source when there is one (`source_reading`): the same file
    # read another way is other content
    source_sha256: str | None = None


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
    execution_status: Literal["succeeded", "failed", "skipped"]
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
    # the mode the assessment ran under (#51); records made before the modes are element-level ones
    mode: SecurityAssessmentMode = SecurityAssessmentMode.CONTENT

    @model_validator(mode="after")
    def _status_rules(self):
        if self.execution_status == "failed" and (self.classification is not None or self.error is None):
            raise ValueError("failed assessment requires error and null classification")
        if (self.execution_status == "skipped") != (self.mode == SecurityAssessmentMode.DISABLED):
            raise ValueError("a skipped assessment is the record of the disabled mode, and only that")
        if self.execution_status == "skipped" and (self.classification is not None or self.findings
                                                   or self.target.items):
            raise ValueError("a skipped assessment judges nothing")
        # the content mode's upload assessment reads the source before any generation; a document-mode one judges
        # the generation it was built into (#51)
        if self.trigger == "upload" and self.mode == SecurityAssessmentMode.CONTENT and self.target.generation is not None:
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
    mode: SecurityAssessmentMode = SecurityAssessmentMode.DOCUMENT


# 3.14 ingestion control


class DocumentControlAction(StrEnum):
    CANCEL = "cancel"
    PAUSE = "pause"
    RESUME = "resume"
    RETRY = "retry"
