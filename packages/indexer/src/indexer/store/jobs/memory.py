"""In-memory JobStore (reads `documents.documents`, `documents.processing` and `security.states`)."""
import copy
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from indexer.contract.common import DocumentId, JobId
from indexer.contract.errors import Error
from indexer.contract.jobs import JobKind, JobStatus
from indexer.store.base import Clock, MemoryDatabase, new_uuid7, utc_now
from indexer.store.errors import store_error
from indexer.store.jobs.interface import (
    GATED_APPROVALS,
    UNFINISHED,
    JobFence,
    JobRecord,
    NewJob,
    check_park_status,
    retry_outcome,
    same_enqueue,
    to_job,
)
from indexer.store.lease import LeaseState, RetryPolicy, grant, reclaim, release, renew, verify

JOBS = "jobs.jobs"
DOCUMENTS = "documents.documents"
PROCESSING = "documents.processing"
SECURITY_STATES = "security.states"


@dataclass(frozen=True)
class _Job:
    job_id: JobId
    new: NewJob
    status: JobStatus
    lease: LeaseState
    created_at: datetime
    updated_at: datetime
    seq: int
    result: dict[str, Any] | None = None
    error: Error | None = None
    progress: dict[str, Any] | None = None


def verify_fence(db: MemoryDatabase, fence: JobFence, now: datetime) -> None:
    """Write-boundary check for other memory stores (call inside their transaction)."""
    row = db.table(JOBS).get(fence.job_id)
    verify(row.lease if row is not None and row.status == JobStatus.LEASED else None, fence.fencing_token, now)


def document_paused(db: MemoryDatabase, document_id: DocumentId) -> bool:
    row = db.table(PROCESSING).get(document_id)
    return row is not None and row.state.pause is not None


class MemoryJobStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def _rows(self) -> dict[JobId, _Job]:
        return self._db.table(JOBS)

    def _record(self, row: _Job) -> JobRecord:
        new = row.new
        fields = {"job_kind": new.job_kind, "document_id": new.document_id, "parent_job_id": new.parent_job_id,
                  "priority": new.priority, "idempotency_key": new.idempotency_key,
                  "expected_generation": new.expected_generation}
        if new.region_ids is not None:
            fields["region_ids"] = new.region_ids
        job = to_job(row.job_id, fields, row.status, row.lease, row.error, row.created_at, row.updated_at,
                     self._clock())
        return JobRecord(job, dict(new.payload), row.result, copy.deepcopy(row.progress))

    def _save(self, row: _Job, **changes) -> _Job:
        row = replace(row, **changes, updated_at=self._clock())
        self._rows()[row.job_id] = row
        return row

    def enqueue(self, new: NewJob) -> JobRecord:
        with self._db.transaction():
            for row in self._rows().values():
                if row.new.idempotency_key == new.idempotency_key:
                    existing = self._record(row)
                    same_enqueue(existing, new)
                    return existing
            if new.document_id not in self._db.table(DOCUMENTS):
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            if new.parent_job_id is not None and new.parent_job_id not in self._rows():
                raise store_error("RESOURCE_NOT_FOUND", "parent job does not exist")
            now = self._clock()
            # A deletion runs whatever the pause (3.14 cancel of a paused document): it is never parked.
            paused = new.job_kind != JobKind.DELETE_DOCUMENT and document_paused(self._db, new.document_id)
            status = JobStatus.PAUSED if paused else JobStatus.QUEUED
            row = _Job(JobId(new_uuid7()), NewJob(**{**new.__dict__, "payload": dict(new.payload)}), status,
                       LeaseState(), now, now, len(self._rows()))
            self._rows()[row.job_id] = row
            return self._record(row)

    def update_waiting_payload(self, job_id: JobId, payload: Mapping[str, Any]) -> JobRecord | None:
        with self._db.transaction():
            row = self._rows().get(job_id)
            if row is None or row.status not in (JobStatus.QUEUED, JobStatus.RETRY_WAIT):
                return None
            new = NewJob(**{**row.new.__dict__, "payload": copy.deepcopy(dict(payload))})
            return self._record(self._save(row, new=new))

    def get(self, job_id: JobId) -> JobRecord | None:
        with self._db.transaction():
            row = self._rows().get(job_id)
            return self._record(row) if row else None

    def list_for_document(self, document_id: DocumentId) -> list[JobRecord]:
        with self._db.transaction():
            rows = sorted((row for row in self._rows().values() if row.new.document_id == document_id),
                          key=lambda row: row.seq)
            return [self._record(row) for row in rows]

    # --- leasing ---

    def _housekeeping(self, now: datetime) -> None:
        for row in list(self._rows().values()):
            if row.status == JobStatus.LEASED and (state := reclaim(row.lease, now)) is not None:
                self._save(row, status=JobStatus.QUEUED, lease=state)
            elif row.status == JobStatus.RETRY_WAIT and row.lease.available_at <= now:
                self._save(row, status=JobStatus.QUEUED)

    def _eligible(self, row: _Job) -> bool:
        if row.new.job_kind == JobKind.DELETE_DOCUMENT:
            return True
        document = self._db.table(DOCUMENTS).get(row.new.document_id)
        security = self._db.table(SECURITY_STATES).get(row.new.document_id)
        return (document is not None and document.deleted_at is None
                and not document_paused(self._db, row.new.document_id)
                and (security is None or security.approval_state not in GATED_APPROVALS))

    def claim(self, owner: str, ttl: timedelta, kinds: Collection[JobKind] | None = None
              ) -> tuple[JobRecord, JobFence] | None:
        with self._db.transaction():
            now = self._clock()
            self._housekeeping(now)
            running: dict[DocumentId, int] = {}
            for row in self._rows().values():
                if row.status == JobStatus.LEASED:
                    running[row.new.document_id] = running.get(row.new.document_id, 0) + 1
            candidates = [row for row in self._rows().values()
                          if row.status == JobStatus.QUEUED
                          and (row.lease.available_at is None or row.lease.available_at <= now)
                          and (kinds is None or row.new.job_kind in kinds) and self._eligible(row)]
            candidates.sort(key=lambda row: (-row.new.priority, running.get(row.new.document_id, 0), row.created_at,
                                             row.seq))
            for row in candidates:
                granted = grant(row.lease, owner, ttl, now)
                if granted is None:
                    continue
                row = self._save(row, status=JobStatus.LEASED, lease=granted, error=None)
                return self._record(row), JobFence(row.job_id, granted.fencing_token)
            return None

    def _held(self, fence: JobFence) -> _Job:
        row = self._rows().get(fence.job_id)
        verify(row.lease if row is not None and row.status == JobStatus.LEASED else None, fence.fencing_token,
               self._clock())
        return row

    def verify(self, fence: JobFence) -> None:
        with self._db.transaction():
            self._held(fence)

    def renew(self, fence: JobFence, ttl: timedelta) -> None:
        with self._db.transaction():
            row = self._held(fence)
            self._save(row, lease=renew(row.lease, fence.fencing_token, ttl, self._clock()))

    def save_progress(self, fence: JobFence, progress: Mapping[str, Any]) -> JobRecord:
        with self._db.transaction():
            return self._record(self._save(self._held(fence), progress=copy.deepcopy(dict(progress))))

    def complete(self, fence: JobFence, result: Mapping[str, Any] | None = None) -> JobRecord:
        with self._db.transaction():
            row = self._held(fence)
            row = self._save(row, status=JobStatus.SUCCEEDED, lease=release(row.lease, fence.fencing_token,
                                                                              self._clock()),
                             result=dict(result) if result is not None else None)
            return self._record(row)

    def fail(self, fence: JobFence, error: Error, *, retryable: bool, policy: RetryPolicy) -> JobRecord:
        with self._db.transaction():
            row = self._held(fence)
            lease, status = retry_outcome(row.lease, fence, retryable=retryable, policy=policy, now=self._clock())
            return self._record(self._save(row, status=status, lease=lease, error=error))

    def park(self, fence: JobFence, status: JobStatus) -> JobRecord:
        status = check_park_status(status)
        with self._db.transaction():
            row = self._held(fence)
            lease = release(row.lease, fence.fencing_token, self._clock())
            return self._record(self._save(row, status=status, lease=lease))

    # --- propagation (3.12) ---

    def _tree(self, document_id: DocumentId) -> list[_Job]:
        """The document's jobs and every job below them through `parent_job_id`."""
        selected = {row.job_id for row in self._rows().values() if row.new.document_id == document_id}
        changed = True
        while changed:
            changed = False
            for row in self._rows().values():
                if row.new.parent_job_id in selected and row.job_id not in selected:
                    selected.add(row.job_id)
                    changed = True
        return [self._rows()[job_id] for job_id in selected]

    def pause_document(self, document_id: DocumentId) -> int:
        with self._db.transaction():
            rows = [row for row in self._tree(document_id) if row.status in (JobStatus.QUEUED, JobStatus.RETRY_WAIT)]
            for row in rows:
                self._save(row, status=JobStatus.PAUSED)
            return len(rows)

    def resume_document(self, document_id: DocumentId) -> int:
        with self._db.transaction():
            rows = [row for row in self._tree(document_id) if row.status == JobStatus.PAUSED]
            for row in rows:
                self._save(row, status=JobStatus.QUEUED)
            return len(rows)

    def cancel_document(self, document_id: DocumentId, *, keep: Collection[JobKind] = (JobKind.DELETE_DOCUMENT,)
                        ) -> int:
        with self._db.transaction():
            rows = [row for row in self._tree(document_id) if row.status in UNFINISHED
                    and row.new.job_kind not in keep]
            for row in rows:
                lease = row.lease
                if row.status == JobStatus.LEASED:  # the running worker's token stops working now
                    lease = replace(lease, owner=None, expires_at=None, fencing_token=lease.fencing_token + 1)
                self._save(row, status=JobStatus.CANCELLED, lease=lease)
            return len(rows)

    def discard_waiting(self, job_ids: Collection[JobId], result: Mapping[str, Any]) -> int:
        with self._db.transaction():
            now = self._clock()
            rows = [row for job_id in job_ids if (row := self._rows().get(job_id)) is not None
                    and row.status in UNFINISHED
                    and (row.status != JobStatus.LEASED or row.lease.expires_at <= now)]
            for row in rows:
                lease = row.lease
                if row.status == JobStatus.LEASED:
                    lease = replace(lease, owner=None, expires_at=None, fencing_token=lease.fencing_token + 1)
                self._save(row, status=JobStatus.CANCELLED, lease=lease, result=dict(result))
            return len(rows)

    def cancel_jobs(self, job_ids: Collection[JobId], result: Mapping[str, Any] | None = None) -> int:
        with self._db.transaction():
            rows = [row for job_id in job_ids if (row := self._rows().get(job_id)) is not None
                    and row.status in UNFINISHED]
            for row in rows:
                lease = row.lease
                if row.status == JobStatus.LEASED:
                    lease = replace(lease, owner=None, expires_at=None, fencing_token=lease.fencing_token + 1)
                self._save(row, status=JobStatus.CANCELLED, lease=lease,
                           result=dict(result) if result is not None else row.result)
            return len(rows)
