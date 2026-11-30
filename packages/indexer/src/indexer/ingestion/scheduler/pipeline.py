"""The first-pass job chain and its idempotency keys (contract 3.12; group 1 I-05 스케줄러 구체화).

`inspect → assess_security → extract → publish` per document, each job the child of the one before it
(`parent_job_id`). A successor is enqueued in the same transaction that completes its parent, keyed by the
parent's job id, so a crash between the two is repaired by re-running the parent and the successor is never
enqueued twice. `extract` follows the assessment only when approval is `not_required`/`approved` (3.13: no
`extract` before the approval decision); the approval hook enqueues the same key later.
"""
from collections.abc import Mapping
from typing import Any

from indexer.contract.common import DocumentId, Generation, JobId
from indexer.contract.ingestion import ProcessingPhase
from indexer.contract.jobs import JobKind
from indexer.store.jobs.interface import NewJob

# Contract 3.12 priority: waiting uploads > reprocessing > bulk rebuilds. Deletion runs first: it only removes.
PRIORITY_DELETE = 300
PRIORITY_UPLOAD = 200
PRIORITY_REPROCESS = 100
PRIORITY_REBUILD = 0

# Phases a first-pass job may still fail the document from (3.1 `failed`: before the basic publication).
FAILABLE_PHASES = frozenset({ProcessingPhase.UPLOADED, ProcessingPhase.INSPECTING,
                             ProcessingPhase.ASSESSING_SECURITY, ProcessingPhase.EXTRACTING})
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


def assess_after(document_id: DocumentId, inspect_job: JobId) -> NewJob:
    return _job(JobKind.ASSESS_SECURITY, document_id, f"assess_security:{inspect_job}", parent=inspect_job)


def extract_after(document_id: DocumentId, assess_job: JobId) -> NewJob:
    return _job(JobKind.EXTRACT, document_id, f"extract:{assess_job}", parent=assess_job)


def reprocess_extract(document_id: DocumentId, event_id: str, request: Mapping[str, Any]) -> NewJob:
    """A reprocess of the whole document from `extract` (3.12); the request fields are the merge key."""
    return _job(JobKind.EXTRACT, document_id, f"extract:{document_id}:reprocess:{event_id}",
                priority=PRIORITY_REPROCESS, payload={"reprocess": dict(request)})


def publish_after(document_id: DocumentId, extract_job: JobId, generation: Generation,
                  payload: Mapping[str, Any]) -> NewJob:
    return _job(JobKind.PUBLISH, document_id, f"publish:{extract_job}", parent=extract_job, generation=generation,
                payload=payload)


def delete_document(document_id: DocumentId) -> NewJob:
    return _job(JobKind.DELETE_DOCUMENT, document_id, f"delete_document:{document_id}", priority=PRIORITY_DELETE)
