"""The first-pass job chain and its idempotency keys (contract 3.12; group 1 I-05 스케줄러 구체화).

`inspect → extract → publish` per document; the extraction judges the document (3.13 #51); each job is the child of
the one before it
(`parent_job_id`). A successor is enqueued in the same transaction that completes its parent, keyed by the
parent's job id, so a crash between the two is repaired by re-running the parent and the successor is never
enqueued twice. A first pass whose assessment needs approval queues its `publish` job, which is not leased before
the decision (`follow_approval`: the document waits in `assessing_security` while approval blocks a first-pass job).
"""
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from indexer.contract.access import ReprocessStatus
from indexer.contract.common import DataPolicy, DocumentId, Generation, JobId
from indexer.contract.ingestion import ApprovalState, ProcessingPhase
from indexer.contract.jobs import JobKind, JobStatus
from indexer.store.jobs.interface import GATED_APPROVALS, JobRecord, NewJob

if TYPE_CHECKING:
    from indexer.ingestion.runtime import IngestionStores

# Contract 3.12 priority: waiting uploads > reprocessing > bulk rebuilds. Deletion runs first: it only removes.
# A successor job (`*_after`) takes the priority of the job that enqueues it: a reprocess stays a reprocess
# through its publish.
PRIORITY_DELETE = 300
PRIORITY_UPLOAD = 200
PRIORITY_REPROCESS = 100
PRIORITY_REBUILD = 0

# Phases a first-pass job may still fail the document from (3.1 `failed`: before the basic publication).
FAILABLE_PHASES = frozenset({ProcessingPhase.UPLOADED, ProcessingPhase.INSPECTING,
                             ProcessingPhase.ASSESSING_SECURITY, ProcessingPhase.EXTRACTING})
REJECTED = "approval_rejected"  # `cancel_reason` of jobs a security rejection ended
# Phases a reprocess (3.12) starts from: the first pass is over; and the statuses of a job not finished yet.
REPROCESSABLE = frozenset({ProcessingPhase.BASIC_PUBLISHED, ProcessingPhase.COMPLETED, ProcessingPhase.HELD_FOR_REVIEW})
UNFINISHED = frozenset({JobStatus.QUEUED, JobStatus.RETRY_WAIT, JobStatus.PAUSED, JobStatus.LEASED})
ACTIVE_PHASES = frozenset(ProcessingPhase) - {ProcessingPhase.DELETING, ProcessingPhase.DELETED}


def _job(kind: JobKind, document_id: DocumentId, key: str, *, parent: JobId | None = None,
         priority: int = PRIORITY_UPLOAD, generation: Generation | None = None,
         payload: Mapping[str, Any] | None = None) -> NewJob:
    return NewJob(kind, document_id, key, priority, parent_job_id=parent, expected_generation=generation,
                  payload=dict(payload or {}))


def upload_inspect(document_id: DocumentId) -> NewJob:
    return _job(JobKind.INSPECT, document_id, f"inspect:{document_id}:upload")


def retry_inspect(document_id: DocumentId, event_id: str) -> NewJob:
    return _job(JobKind.INSPECT, document_id, f"inspect:{document_id}:retry:{event_id}")


def extract_after(document_id: DocumentId, parent_job: JobId, priority: int = PRIORITY_UPLOAD,
                  payload: Mapping[str, Any] | None = None) -> NewJob:
    """The extraction right after the inspection; `payload`: what a request gave the waiting inspection (3.16)."""
    return _job(JobKind.EXTRACT, document_id, f"extract:{parent_job}", parent=parent_job, priority=priority,
                payload=payload)


def reprocess_extract(document_id: DocumentId, event_id: str, request: Mapping[str, Any],
                      data_policy: DataPolicy, requested_by: dict[str, Any] | None = None, *,
                      source_reading: Mapping[str, Any] | None = None,
                      page_ocr: Mapping[str, Any] | None = None, takeover: str | None = None,
                      refine: Mapping[str, Any] | None = None) -> NewJob:
    """A reprocess of the whole document from `extract` (3.12); the request fields are the merge key and the
    requester's policy (`data_policy`) applies to the whole reprocess. `source_reading`: the declaration this
    reprocess reads the source with (the document's own after the request's change; empty: none), when the request
    changes it — every read of the reprocess uses it, and the document takes it when the reprocess is published.
    `page_ocr`: the same for the OCR of the page reading (`ingestion.page_ocr.payload_of`)."""
    return _job(JobKind.EXTRACT, document_id, f"extract:{document_id}:reprocess:{event_id}",
                priority=PRIORITY_REPROCESS, payload={"reprocess": dict(request),
                                                      "data_policy": data_policy.to_contract(),
                                                      **({"source_reading": dict(source_reading)}
                                                         if source_reading is not None else {}),
                                                      **(dict(page_ocr) if page_ocr is not None else {}),
                                                      **({"requested_by": requested_by} if requested_by else {}),
                                                      **({"takeover": takeover} if takeover else {}),
                                                      **({"refine": dict(refine)} if refine else {})})


def replaced_extract(document_id: DocumentId, event_id: str, payload: Mapping[str, Any],
                     priority: int = PRIORITY_UPLOAD) -> NewJob:
    """The first-pass extraction a new request put in the place of the waiting one (3.16): still the first pass."""
    return _job(JobKind.EXTRACT, document_id, f"extract:{document_id}:replace:{event_id}", payload=payload,
                priority=priority)


def publish_after(document_id: DocumentId, extract_job: JobId, generation: Generation,
                  payload: Mapping[str, Any], priority: int = PRIORITY_UPLOAD) -> NewJob:
    return _job(JobKind.PUBLISH, document_id, f"publish:{extract_job}", parent=extract_job, generation=generation,
                payload=payload, priority=priority)


def refine_after(document_id: DocumentId, parent_job: JobId, payload: Mapping[str, Any],
                 priority: int = PRIORITY_UPLOAD) -> NewJob:
    """The review of the generation `payload.base_generation` (3.16)."""
    return _job(JobKind.REFINE_REGION, document_id, f"refine:{parent_job}", parent=parent_job, payload=payload,
                priority=priority)


def requested_review(document_id: DocumentId, event_id: str, payload: Mapping[str, Any]) -> NewJob:
    return _job(JobKind.REFINE_REGION, document_id, f"refine:{document_id}:{event_id}", payload=payload,
                priority=PRIORITY_REPROCESS)


def delete_document(document_id: DocumentId) -> NewJob:
    return _job(JobKind.DELETE_DOCUMENT, document_id, f"delete_document:{document_id}", priority=PRIORITY_DELETE)


def reprocess_status(jobs: list[JobRecord], approval: ApprovalState) -> ReprocessStatus | None:
    """The latest reprocess of a document from its jobs (3.12): its `extract` job and the `publish` job that
    follows it. `approval`: the document's approval state — a queued publish of a `pending` document waits for
    the decision. A reprocess cancelled by a rejection is `rejected` by the reason recorded on its job
    (`REJECTED`). None when never reprocessed."""
    approval_waiting = approval == ApprovalState.PENDING
    extracts = [record for record in jobs if record.job.job_kind == JobKind.EXTRACT
                and record.payload.get("reprocess") is not None]
    if not extracts:
        return None
    extract = extracts[-1]
    reviews = [record for record in jobs if record.job.job_kind == JobKind.REFINE_REGION
               and record.job.parent_job_id == extract.job_id]  # 3.16: between the extraction and the publication
    parents = {extract.job_id, *(record.job_id for record in reviews)}
    publishes = [record for record in jobs if record.job.job_kind == JobKind.PUBLISH
                 and record.job.parent_job_id in parents]
    current = publishes[-1] if publishes else reviews[-1] if reviews else extract
    status = current.job.status
    if status in (JobStatus.QUEUED, JobStatus.RETRY_WAIT):
        state = "approval_required" if publishes and approval_waiting else "publishing" if publishes else "waiting"
    elif status == JobStatus.LEASED:
        state = "publishing" if publishes else "running"
    elif status == JobStatus.SUCCEEDED:
        if publishes:
            state = "completed"
        elif (extract.result or {}).get("held_for_review"):
            state = "held_for_review"
        elif (extract.result or {}).get("unchanged"):
            state = "completed"  # nothing new was read: the active generation stays, there is nothing to publish
        else:
            state = "publishing"  # the publish job is being enqueued with the extract's completion
    else:
        state = {JobStatus.PAUSED: "paused", JobStatus.FAILED: "failed", JobStatus.CANCELLED: "cancelled"}[status]
        if status == JobStatus.CANCELLED and (current.result or {}).get("cancel_reason") == REJECTED:
            state = "rejected"  # recorded when the job was cancelled by the rejection, never inferred later
    return ReprocessStatus(state=state, job_id=current.job_id, updated_at=current.job.updated_at)


def follow_approval(stores: "IngestionStores", document_id: DocumentId, quality_warnings: list[str] | None = None) -> None:
    """A document with an unfinished first-pass job is in `assessing_security` exactly while its approval blocks
    that job (contract 3.1, 3.12 임대 조건): no lease is granted on it until the decision, whichever job it is and
    however far it got. Out of the wait it is in the phase of that job: `inspecting` for an inspection,
    `extracting` for the extraction and the publication. Called in every transaction that changes either side — the
    recording of an assessment, a decision, or the end of a job — so what the job does afterwards (retry, park,
    a lost lease) needs no phase change of its own. The approval is read with the processing row locked (the stores'
    lock order) and never from a judgment made earlier."""
    with stores.db.transaction():
        processing = stores.documents.get_processing_state(document_id, lock=True)
        first_pass = {ProcessingPhase.UPLOADED, ProcessingPhase.INSPECTING, ProcessingPhase.ASSESSING_SECURITY,
                      ProcessingPhase.EXTRACTING}
        if processing is None or processing.phase not in first_pass:
            return
        pending = {job.job.job_kind for job in stores.jobs.list_for_document(document_id)
                   if job.job.job_kind != JobKind.DELETE_DOCUMENT and job.status in UNFINISHED
                   and job.payload.get("reprocess") is None}
        if not pending:
            return
        security = stores.security.get_state(document_id)
        phase = processing.phase
        if security is not None and security.approval_state in GATED_APPROVALS:
            phase = ProcessingPhase.ASSESSING_SECURITY
        elif phase == ProcessingPhase.ASSESSING_SECURITY:
            phase = ProcessingPhase.INSPECTING if JobKind.INSPECT in pending else ProcessingPhase.EXTRACTING
        stores.documents.transition(document_id, phase, expected={processing.phase},
                                    quality_warnings=quality_warnings, exact=True)
