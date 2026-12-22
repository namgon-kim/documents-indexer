"""Contract 3.12 `Job`, `JobKind`, `JobStatus`, `ReprocessRequest` and 3.14 `DocumentChangeEvent`."""
from datetime import datetime
from enum import StrEnum
from typing import Literal

from indexer.contract.base import ContractModel
from indexer.contract.common import Actor, DataPolicy, DocumentId, Generation, JobId, RegionId, RunId
from indexer.contract.documents import PageOcr, SourceReadingChange
from indexer.contract.enums import RouteId
from indexer.contract.errors import Error
from indexer.contract.ingestion import DocumentControlAction, Lease
from indexer.contract.model_refs import ModelSelection

# 3.12


class JobKind(StrEnum):
    INSPECT = "inspect"
    ASSESS_SECURITY = "assess_security"
    EXTRACT = "extract"
    REFINE_REGION = "refine_region"
    BUILD_MODEL = "build_model"
    REPRESENT = "represent"
    EMBED = "embed"
    PUBLISH = "publish"
    DELETE_DOCUMENT = "delete_document"
    REBUILD_MODEL = "rebuild_model"
    SEMANTIC_RELATION_EXTRACTION = "semantic_relation_extraction"


class JobStatus(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    SUCCEEDED = "succeeded"
    RETRY_WAIT = "retry_wait"
    FAILED = "failed"
    PAUSED = "paused"
    CANCELLED = "cancelled"


FINISHED_JOB_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED})

# The 3.12 transition diagram, `leased → queued` being the lease expiry (with a new fencing token).
JOB_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset({JobStatus.LEASED, JobStatus.PAUSED, JobStatus.CANCELLED}),
    JobStatus.LEASED: frozenset({JobStatus.SUCCEEDED, JobStatus.RETRY_WAIT, JobStatus.FAILED, JobStatus.PAUSED,
                                 JobStatus.CANCELLED, JobStatus.QUEUED}),
    JobStatus.RETRY_WAIT: frozenset({JobStatus.QUEUED, JobStatus.PAUSED, JobStatus.CANCELLED}),
    JobStatus.PAUSED: frozenset({JobStatus.QUEUED, JobStatus.CANCELLED}),
    JobStatus.SUCCEEDED: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}


class Job(ContractModel):
    job_id: JobId
    job_kind: JobKind
    document_id: DocumentId
    parent_job_id: JobId | None
    region_ids: list[RegionId] | None = None
    priority: int
    status: JobStatus
    attempt_count: int
    idempotency_key: str
    lease: Lease | None
    expected_generation: Generation | None
    available_at: datetime | None = None
    error: Error | None = None
    created_at: datetime
    updated_at: datetime


class ReprocessRequester(ContractModel):
    actor: Actor
    run_id: RunId | None = None


class ReprocessRequest(ContractModel):
    document_id: DocumentId
    region_ids: list[RegionId] | None = None
    reason: Literal["query_time", "operator", "user_request", "policy_change", "model_version_change",
                    "user_override"]
    requested_by: ReprocessRequester
    data_policy: DataPolicy | None = None
    requested_route: RouteId | None = None
    from_step: Literal["assess_security", "extract", "build_model", "represent", "embed"] | None = None
    model_selection: ModelSelection | None = None
    source_reading: SourceReadingChange | None = None
    page_ocr: PageOcr | Literal["auto"] | None = None
    scope: Literal["all", "unprocessed"] | None = None


# 3.14

ChangeEventAction = DocumentControlAction | Literal["reprocess", "set_tags", "set_access_tags", "set_revision",
                                                    "persist"]


class DocumentChangeEvent(ContractModel):
    event_id: str
    document_id: DocumentId
    action: ChangeEventAction
    requested_by: Actor
    requested_at: datetime
    accepted: bool
    error: Error | None = None
