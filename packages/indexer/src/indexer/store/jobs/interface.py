"""JobStore: the ingestion job queue (contract 3.12; plan F-03 `jobs.jobs`, F-04, group 1 I-05).

Rules
- `enqueue` applies an `idempotency_key` once: the same key with the same job returns the existing job, the same
  key with another job is `INVALID_REQUEST`. A job enqueued while its document is paused starts `paused`.
- Leases use `store.lease` (grant increments `fencing_token` and `attempt_count`). `claim` leases the next
  eligible `queued` job: due `retry_wait` jobs are queued first and expired leases are reclaimed with a new
  token (3.12 `leased → queued`).
- Lease restrictions (3.12 임대 조건): except `delete_document`, a job is not leased while its document is
  deleted, paused (`DocumentProcessingState.pause`) or its approval is `pending`/`rejected`.
- Order: priority (higher first), then the document with fewer leased jobs (one large document does not take
  every worker), then age.
- Worker writes carry a `JobFence` (job id + fencing token). Every store that receives a worker's result calls
  `verify` (or the backend's `verify_fence`) inside its own write transaction (`STALE_WORKER`, contract 4.5).
- `pause_document`, `resume_document` and `cancel_document` act on the document's jobs and on every job below
  them through `parent_job_id` (3.12 전파). Cancelling a leased job invalidates its token at once, so the late
  result of that worker is rejected by every store.

Lock order (PostgreSQL): document rows (`documents`, `processing`) before job rows, as in the control service.
"""
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from indexer.contract.common import DocumentId, Generation, JobId, RegionId
from indexer.contract.errors import Error
from indexer.contract.ingestion import ApprovalState
from indexer.contract.jobs import Job, JobKind, JobStatus
from indexer.store.base import same_or_conflict
from indexer.store.lease import NEVER, LeaseState, RetryPolicy, fail_attempt, release

GATED_APPROVALS = frozenset({ApprovalState.PENDING, ApprovalState.REJECTED})
UNFINISHED = frozenset({JobStatus.QUEUED, JobStatus.LEASED, JobStatus.RETRY_WAIT, JobStatus.PAUSED})
PARKED = frozenset({JobStatus.PAUSED, JobStatus.CANCELLED, JobStatus.QUEUED})


@dataclass(frozen=True)
class JobFence:
    """The worker's proof of its lease, carried by every result write."""
    job_id: JobId
    fencing_token: int


@dataclass(frozen=True)
class NewJob:
    job_kind: JobKind
    document_id: DocumentId
    idempotency_key: str
    priority: int
    parent_job_id: JobId | None = None
    expected_generation: Generation | None = None
    region_ids: list[RegionId] | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)

    def identity(self) -> dict[str, Any]:
        """What the idempotency key stands for (compared on a repeated enqueue)."""
        return {"job_kind": str(self.job_kind), "document_id": self.document_id,
                "parent_job_id": self.parent_job_id, "expected_generation": self.expected_generation,
                "region_ids": self.region_ids, "payload": dict(self.payload)}


@dataclass(frozen=True)
class JobRecord:
    job: Job
    payload: dict[str, Any]
    result: dict[str, Any] | None
    progress: dict[str, Any] | None = None  # outputs confirmed by an attempt that held the lease (`save_progress`)

    @property
    def job_id(self) -> JobId:
        return self.job.job_id

    @property
    def status(self) -> JobStatus:
        return self.job.status

    def identity(self) -> dict[str, Any]:
        job = self.job
        return {"job_kind": str(job.job_kind), "document_id": job.document_id, "parent_job_id": job.parent_job_id,
                "expected_generation": job.expected_generation, "region_ids": job.region_ids,
                "payload": self.payload}


def same_enqueue(existing: JobRecord, new: NewJob) -> None:
    same_or_conflict(existing.identity(), new.identity(), f"job {new.idempotency_key}")


def to_job(job_id: JobId, new_fields: Mapping[str, Any], status: JobStatus, lease: LeaseState, error: Error | None,
           created_at: datetime, updated_at: datetime, now: datetime) -> Job:
    values = dict(new_fields) | {
        "job_id": job_id, "status": status, "attempt_count": lease.attempt_count,
        "lease": lease.lease(now) if status == JobStatus.LEASED else None,
        "created_at": created_at, "updated_at": updated_at}
    if lease.available_at is not None and lease.available_at != NEVER and status in (
            JobStatus.RETRY_WAIT, JobStatus.QUEUED, JobStatus.PAUSED):
        values["available_at"] = lease.available_at
    if error is not None:
        values["error"] = error
    return Job.model_validate(values)


class JobStore(Protocol):
    def enqueue(self, new: NewJob) -> JobRecord: ...

    def get(self, job_id: JobId) -> JobRecord | None: ...

    def list_for_document(self, document_id: DocumentId) -> list[JobRecord]:
        """The document's jobs in creation order."""

    def claim(self, owner: str, ttl: timedelta, kinds: Collection[JobKind] | None = None
              ) -> tuple[JobRecord, JobFence] | None: ...

    def verify(self, fence: JobFence) -> None:
        """`STALE_WORKER` unless the fence's job is leased with this token and the lease has not expired."""

    def renew(self, fence: JobFence, ttl: timedelta) -> None: ...

    def update_waiting_payload(self, job_id: JobId, payload: Mapping[str, Any]) -> JobRecord | None:
        """Replace the payload of a job nobody holds yet (`queued` or `retry_wait`): a request merged into it
        (3.12) changes what it runs with. None when the job is no longer waiting."""

    def save_progress(self, fence: JobFence, progress: Mapping[str, Any]) -> JobRecord:
        """Replace the job's `progress` under the fence (`STALE_WORKER` otherwise): a later attempt reuses only
        outputs whose reference was written while their attempt held the lease."""

    def complete(self, fence: JobFence, result: Mapping[str, Any] | None = None) -> JobRecord: ...

    def fail(self, fence: JobFence, error: Error, *, retryable: bool, policy: RetryPolicy) -> JobRecord:
        """`retry_wait` with the backoff time, or `failed` when not retryable or attempts are exhausted."""

    def park(self, fence: JobFence, status: JobStatus) -> JobRecord:
        """A worker stops at a checkpoint: `paused` (document paused), `cancelled` (document deleted) or
        `queued` (lease restriction appeared: waits for approval)."""

    def pause_document(self, document_id: DocumentId) -> int: ...

    def resume_document(self, document_id: DocumentId) -> int: ...

    def cancel_document(self, document_id: DocumentId, *, keep: Collection[JobKind] = (JobKind.DELETE_DOCUMENT,)
                        ) -> int: ...

    def discard_waiting(self, job_ids: Collection[JobId], result: Mapping[str, Any]) -> int:
        """Cancel the listed jobs nobody is working on (`queued`, `retry_wait`, `paused`, or `leased` with an expired
        lease); a job a worker holds stays. Returns how many were cancelled: a request that replaces waiting work
        rolls back unless that is all of them (3.16)."""

    def cancel_jobs(self, job_ids: Collection[JobId], result: Mapping[str, Any] | None = None) -> int:
        """Cancel the listed jobs that are not finished (a leased one loses its token); the others stay.
        `result`: why, recorded on each cancelled job when it ends (`cancel_reason`)."""


def check_park_status(status: JobStatus) -> JobStatus:
    status = JobStatus(status)
    if status not in PARKED:
        raise ValueError("a worker parks a job as paused, cancelled or queued")
    return status


def retry_outcome(lease: LeaseState, fence: JobFence, *, retryable: bool, policy: RetryPolicy, now: datetime
                  ) -> tuple[LeaseState, JobStatus]:
    """Release after a failed attempt (`lease.fail_attempt`); permanent when not retryable or exhausted."""
    if not retryable:
        return release(lease, fence.fencing_token, now), JobStatus.FAILED
    state, retry_at = fail_attempt(lease, fence.fencing_token, policy, now)
    return state, JobStatus.RETRY_WAIT if retry_at is not None else JobStatus.FAILED
