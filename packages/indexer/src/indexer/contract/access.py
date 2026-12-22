"""Contract 4.9 access filter and document status view (types only; access judgment lives in indexer.access)."""
from datetime import datetime
from typing import Any, Literal

from indexer.contract.base import ContractModel
from indexer.contract.common import AccessScope, CollectionId, DocumentId, JobId, UserId
from indexer.contract.ingestion import (
    ApprovalState,
    AssessmentState,
    FailureReason,
    ProcessingPhase,
    UserAction,
)
from indexer.contract.values import Fraction


class AccessFilterRequested(ContractModel):
    # Field types are not written in 4.9; they follow RunRequest.requested_scope (7.1).
    collection_ids: list[CollectionId] | None = None
    document_ids: list[DocumentId] | None = None
    tags: list[str] | None = None


class AccessFilter(ContractModel):
    scope: AccessScope
    requested: AccessFilterRequested
    user_id: UserId
    can_access_other_documents: bool
    excluded_document_ids: list[DocumentId]


class DocumentFailureSummary(ContractModel):
    reason: FailureReason
    user_action: UserAction


class ReprocessStatus(ContractModel):
    """The latest reprocess of the document (3.12), apart from the searchable state of its active generation
    (which stays searchable while the reprocess runs). Ahead of the contract text: an implementation field."""
    state: Literal["waiting", "running", "publishing", "approval_required", "held_for_review", "paused",
                   "completed", "failed", "cancelled", "rejected"]
    job_id: JobId
    updated_at: datetime


class ExtractionProgress(ContractModel):
    """The layout route of an extraction in progress (ahead of the contract text: an implementation field). Counts
    of the parser calls the plan holds, read, recorded as failed and still to read; when the call in flight started;
    the last progress and the last error code. A parser reports nothing inside one call, so no share of it is
    estimated."""
    units: int
    done: int
    failed: int
    waiting: int
    calling_since: datetime | None = None
    last_progress_at: datetime | None = None
    last_error: str | None = None


class ReadingCounts(ContractModel):
    """Parser calls of one kind: in the plan, read, recorded as failed, and left unread (no parser could be used)."""
    units: int
    done: int
    failed: int
    waiting: int


class ImageOcrStatus(ContractModel):
    """The OCR of the images the extraction sent alone (contract 4.9 `reading.image_ocr`): the OCR model that read
    them, and how many were left unread because no OCR model could be used, with why (`no_model`: none registered,
    selected, enabled or fit; `external_denied`: the data policy forbids sending them outside). Never a document
    parser's reading in its place."""
    model: dict[str, Any] | None = None
    deferred: int = 0
    reason: Literal["no_model", "external_denied"] | None = None


class ReadingSummary(ContractModel):
    """What the extraction that made the active generation read with a parser (ahead of the contract text: an
    implementation field): all its calls (pages and images, or the images of an Office or HWP document) and the
    images alone. `failed` and `waiting` are what the generation leaves unread."""
    units: ReadingCounts
    images: ReadingCounts
    # What a reprocess of the unprocessed ranges (3.12 `scope = unprocessed`) would read now, and why it cannot be
    # asked for (None: it can) — no result to reuse, or no parser the document's data policy lets it use.
    unprocessed: int = 0  # source units (pages and pictures) the extraction left unread
    reprocessable: int = 0  # of them, what a reprocess can read (not a picture the source could not give)
    reprocess_unavailable: str | None = None
    # pages with a picture the image parser cannot be given: only a reprocess with the whole-document parser reads it
    unplaced_pages: int = 0
    # The OCR of the page reading in force when the extraction was planned, each value with what decided it
    # (`request`, `document`, `operator_default`, `product_default`), and the parser that read the pages (contract 2.4)
    page_ocr: dict[str, Any] | None = None
    image_ocr: ImageOcrStatus | None = None


class DocumentStatusView(ContractModel):
    document_id: DocumentId
    file_name: str
    phase: ProcessingPhase
    refinement_progress: Fraction | None
    searchable: bool
    paused: bool
    failure: DocumentFailureSummary | None
    assessment_state: AssessmentState | None = None
    approval_state: ApprovalState | None = None
    # Ahead of the contract text (0.5.0): `DocumentProcessingState.quality_warnings` (3.1), empty when none.
    warnings: list[str]
    updated_at: datetime
    # Ahead of the contract text: the latest reprocess, None when the document was never reprocessed.
    reprocess: ReprocessStatus | None = None
    # Ahead of the contract text: the parser calls of the extraction in progress, None when none runs.
    extraction: ExtractionProgress | None = None
    # Ahead of the contract text: what the extraction of the active generation read with a parser, None when it
    # called none (or the generation was not made by an extraction that kept its plan).
    reading: ReadingSummary | None = None
    # Ahead of the contract text: with `paused`, whether a running job is still finishing its step (`stopping`) or
    # nothing runs any more (`stopped`).
    pause_state: Literal["stopping", "stopped"] | None = None
