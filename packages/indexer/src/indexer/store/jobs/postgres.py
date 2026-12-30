"""PostgreSQL JobStore (schema `jobs`; reads `documents.documents`, `documents.processing`, `security.states`).

`claim` picks a candidate with `FOR UPDATE OF j SKIP LOCKED` and locks nothing else, so it never waits on the
document rows the control service locks before it updates jobs. Expired leases and due retries are requeued in a
transaction of their own: PostgreSQL checks a row's foreign keys again when one transaction updates it twice, which
would take the document row after the job row. A pause or cancel that commits after the pick
reaches the leased job through its next checkpoint (pause) or a revoked token (cancel).
"""
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from indexer.contract.common import DocumentId, JobId
from indexer.contract.errors import Error
from indexer.contract.jobs import JobKind, JobStatus
from indexer.store.base import Clock, new_uuid7, utc_now
from indexer.store.db import Database, jsonb
from indexer.store.errors import store_error
from indexer.store.jobs.interface import (
    UNFINISHED,
    JobFence,
    JobRecord,
    NewJob,
    check_park_status,
    retry_outcome,
    same_enqueue,
    to_job,
)
from indexer.store.lease import LeaseState, RetryPolicy, grant, release, renew, verify

_GATED = "('pending', 'rejected')"
_TREE = """WITH RECURSIVE tree AS (
        SELECT job_id FROM {jobs}.jobs WHERE document_id = %s
        UNION SELECT j.job_id FROM {jobs}.jobs j JOIN tree t ON j.parent_job_id = t.job_id)"""


def _lease(row: dict) -> LeaseState:
    return LeaseState(row["lease_owner"], row["lease_expires_at"], row["fencing_token"], row["attempt_count"],
                      row["available_at"])


def verify_fence(db: Database, conn, fence: JobFence, now: datetime) -> None:
    """Write-boundary check for other PostgreSQL stores, inside their transaction (`FOR SHARE` keeps a
    concurrent cancel from revoking the token before this transaction ends)."""
    row = db.one(conn, """SELECT status, lease_owner, lease_expires_at, fencing_token, attempt_count, available_at
        FROM {jobs}.jobs WHERE job_id = %s FOR SHARE""", (fence.job_id,))
    verify(_lease(row) if row is not None and row["status"] == JobStatus.LEASED else None, fence.fencing_token, now)


class PostgresJobStore:
    def __init__(self, db: Database, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def _record(self, row: dict) -> JobRecord:
        fields = {"job_kind": row["job_kind"], "document_id": row["document_id"],
                  "parent_job_id": row["parent_job_id"], "priority": row["priority"],
                  "idempotency_key": row["idempotency_key"], "expected_generation": row["expected_generation"]}
        if row["region_ids"] is not None:
            fields["region_ids"] = row["region_ids"]
        error = Error.model_validate(row["error"]) if row["error"] is not None else None
        job = to_job(row["job_id"], fields, JobStatus(row["status"]), _lease(row), error, row["created_at"],
                     row["updated_at"], self._clock())
        return JobRecord(job, row["payload"], row["result"], row["progress"])

    def _row(self, conn, job_id: JobId, lock: str = "") -> dict | None:
        return self._db.one(conn, f"SELECT * FROM {{jobs}}.jobs WHERE job_id = %s {lock}", (job_id,))

    def _store(self, conn, job_id: JobId, status: JobStatus, lease: LeaseState, **extra) -> dict:
        sets = "".join(f", {name} = %({name})s" for name in extra)
        params = {"job_id": job_id, "status": status.value, "owner": lease.owner, "expires": lease.expires_at,
                  "token": lease.fencing_token, "attempts": lease.attempt_count, "available": lease.available_at,
                  "now": self._clock(), **extra}
        return self._db.one(conn, f"""UPDATE {{jobs}}.jobs SET status = %(status)s, lease_owner = %(owner)s,
            lease_expires_at = %(expires)s, fencing_token = %(token)s, attempt_count = %(attempts)s,
            available_at = %(available)s, updated_at = %(now)s{sets} WHERE job_id = %(job_id)s RETURNING *""", params)

    def enqueue(self, new: NewJob) -> JobRecord:
        with self._db.transaction() as conn:
            existing = self._db.one(conn, "SELECT * FROM {jobs}.jobs WHERE idempotency_key = %s",
                                    (new.idempotency_key,))
            if existing is None:
                # Lock order document row → processing row → job rows (the insert's foreign key check would take
                # the document row after the processing row otherwise, against a control request's order).
                document = self._db.one(conn, "SELECT 1 FROM {documents}.documents WHERE document_id = %s FOR SHARE",
                                        (new.document_id,))
                if document is None:
                    raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
                if new.parent_job_id is not None and self._row(conn, new.parent_job_id) is None:
                    raise store_error("RESOURCE_NOT_FOUND", "parent job does not exist")
                # Shared lock: a pause or resume in flight (`set_pause` holds the row) is seen, not missed.
                paused = self._db.one(conn, """SELECT paused FROM {documents}.processing WHERE document_id = %s
                    FOR SHARE""", (new.document_id,))
                # A deletion runs whatever the pause (3.14 cancel of a paused document): it is never parked.
                parked = new.job_kind != JobKind.DELETE_DOCUMENT and paused and paused["paused"]
                status = JobStatus.PAUSED if parked else JobStatus.QUEUED
                now = self._clock()
                existing = self._db.one(conn, """INSERT INTO {jobs}.jobs (job_id, job_kind, document_id,
                    parent_job_id, region_ids, priority, status, idempotency_key, expected_generation, payload,
                    created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (idempotency_key) DO NOTHING RETURNING *""",
                                        (new_uuid7(), new.job_kind.value, new.document_id, new.parent_job_id,
                                         jsonb(new.region_ids), new.priority, status.value, new.idempotency_key,
                                         new.expected_generation, Jsonb(dict(new.payload)), now, now))
                if existing is not None:
                    return self._record(existing)
                existing = self._db.one(conn, "SELECT * FROM {jobs}.jobs WHERE idempotency_key = %s",
                                        (new.idempotency_key,))
            record = self._record(existing)
            same_enqueue(record, new)
            return record

    def get(self, job_id: JobId) -> JobRecord | None:
        with self._db.transaction() as conn:
            row = self._row(conn, job_id)
            return self._record(row) if row else None

    def list_for_document(self, document_id: DocumentId) -> list[JobRecord]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT * FROM {jobs}.jobs WHERE document_id = %s
                ORDER BY created_at, job_id""", (document_id,))
            return [self._record(row) for row in rows]

    # --- leasing ---

    def _housekeeping(self, conn, now: datetime) -> None:
        # Rows another transaction holds (a cancel or pause of the document's job tree) are skipped, not waited
        # for: housekeeping never takes part in a lock cycle, and the next claim picks them up.
        self._db.run(conn, """UPDATE {jobs}.jobs SET status = 'queued', lease_owner = NULL,
            lease_expires_at = NULL, fencing_token = fencing_token + 1, updated_at = %s
            WHERE job_id IN (SELECT job_id FROM {jobs}.jobs WHERE status = 'leased' AND lease_expires_at <= %s
                             ORDER BY job_id FOR UPDATE SKIP LOCKED)""", (now, now))
        self._db.run(conn, """UPDATE {jobs}.jobs SET status = 'queued', updated_at = %s
            WHERE job_id IN (SELECT job_id FROM {jobs}.jobs WHERE status = 'retry_wait' AND available_at <= %s
                             ORDER BY job_id FOR UPDATE SKIP LOCKED)""", (now, now))

    def claim(self, owner: str, ttl: timedelta, kinds: Collection[JobKind] | None = None
              ) -> tuple[JobRecord, JobFence] | None:
        now = self._clock()
        kinds_filter = "AND j.job_kind = ANY(%(kinds)s)" if kinds is not None else ""
        with self._db.transaction() as conn:  # committed before the claim updates a requeued row (module doc)
            self._housekeeping(conn, now)
        with self._db.transaction() as conn:
            row = self._db.one(conn, f"""SELECT j.* FROM {{jobs}}.jobs j
                JOIN {{documents}}.documents d ON d.document_id = j.document_id
                LEFT JOIN {{documents}}.processing p ON p.document_id = j.document_id
                LEFT JOIN {{security}}.states s ON s.document_id = j.document_id
                WHERE j.status = 'queued' AND (j.available_at IS NULL OR j.available_at <= %(now)s) {kinds_filter}
                  AND (j.job_kind = 'delete_document' OR (d.deleted_at IS NULL AND NOT coalesce(p.paused, false)
                       AND coalesce(s.approval_state, '') NOT IN {_GATED}))
                ORDER BY j.priority DESC,
                  (SELECT count(*) FROM {{jobs}}.jobs r WHERE r.document_id = j.document_id AND r.status = 'leased'),
                  j.created_at, j.job_id
                LIMIT 1 FOR UPDATE OF j SKIP LOCKED""",
                               {"now": now, "kinds": [str(kind) for kind in kinds] if kinds is not None else None})
            if row is None:
                return None
            granted = grant(_lease(row), owner, ttl, now)
            if granted is None:
                return None
            row = self._store(conn, row["job_id"], JobStatus.LEASED, granted, error=None)
            return self._record(row), JobFence(row["job_id"], granted.fencing_token)

    def _held(self, conn, fence: JobFence) -> dict:
        row = self._row(conn, fence.job_id, "FOR UPDATE")
        verify(_lease(row) if row is not None and row["status"] == JobStatus.LEASED else None, fence.fencing_token,
               self._clock())
        return row

    def verify(self, fence: JobFence) -> None:
        with self._db.transaction() as conn:
            verify_fence(self._db, conn, fence, self._clock())

    def renew(self, fence: JobFence, ttl: timedelta) -> None:
        with self._db.transaction() as conn:
            row = self._held(conn, fence)
            self._store(conn, fence.job_id, JobStatus.LEASED, renew(_lease(row), fence.fencing_token, ttl,
                                                                     self._clock()))

    def update_waiting_payload(self, job_id: JobId, payload: Mapping[str, Any]) -> JobRecord | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, "UPDATE {jobs}.jobs SET payload = %s, updated_at = %s WHERE job_id = %s"
                                     " AND status IN ('queued', 'retry_wait') RETURNING *",
                               (Jsonb(dict(payload)), self._clock(), job_id))
            return self._record(row) if row else None

    def save_progress(self, fence: JobFence, progress: Mapping[str, Any]) -> JobRecord:
        with self._db.transaction() as conn:
            self._held(conn, fence)
            row = self._db.one(conn, "UPDATE {jobs}.jobs SET progress = %s, updated_at = %s WHERE job_id = %s RETURNING *",
                               (Jsonb(dict(progress)), self._clock(), fence.job_id))
            return self._record(row)

    def complete(self, fence: JobFence, result: Mapping[str, Any] | None = None) -> JobRecord:
        with self._db.transaction() as conn:
            row = self._held(conn, fence)
            lease = release(_lease(row), fence.fencing_token, self._clock())
            return self._record(self._store(conn, fence.job_id, JobStatus.SUCCEEDED, lease,
                                            result=jsonb(dict(result) if result is not None else None)))

    def fail(self, fence: JobFence, error: Error, *, retryable: bool, policy: RetryPolicy) -> JobRecord:
        with self._db.transaction() as conn:
            row = self._held(conn, fence)
            lease, status = retry_outcome(_lease(row), fence, retryable=retryable, policy=policy, now=self._clock())
            return self._record(self._store(conn, fence.job_id, status, lease, error=Jsonb(error.to_contract())))

    def park(self, fence: JobFence, status: JobStatus) -> JobRecord:
        status = check_park_status(status)
        with self._db.transaction() as conn:
            row = self._held(conn, fence)
            return self._record(self._store(conn, fence.job_id, status,
                                            release(_lease(row), fence.fencing_token, self._clock())))

    # --- propagation (3.12) ---

    def pause_document(self, document_id: DocumentId) -> int:
        with self._db.transaction() as conn:
            return self._db.run(conn, f"""{_TREE} UPDATE {{jobs}}.jobs SET status = 'paused', updated_at = %s
                WHERE job_id IN (SELECT job_id FROM tree) AND status IN ('queued', 'retry_wait')""",
                                (document_id, self._clock()))

    def resume_document(self, document_id: DocumentId) -> int:
        with self._db.transaction() as conn:
            return self._db.run(conn, f"""{_TREE} UPDATE {{jobs}}.jobs SET status = 'queued', updated_at = %s
                WHERE job_id IN (SELECT job_id FROM tree) AND status = 'paused'""", (document_id, self._clock()))

    def cancel_document(self, document_id: DocumentId, *, keep: Collection[JobKind] = (JobKind.DELETE_DOCUMENT,)
                        ) -> int:
        with self._db.transaction() as conn:
            return self._db.run(conn, f"""{_TREE} UPDATE {{jobs}}.jobs SET status = 'cancelled',
                fencing_token = fencing_token + CASE WHEN status = 'leased' THEN 1 ELSE 0 END,
                lease_owner = NULL, lease_expires_at = NULL, updated_at = %s
                WHERE job_id IN (SELECT job_id FROM tree) AND status = ANY(%s) AND NOT (job_kind = ANY(%s))""",
                                (document_id, self._clock(), [status.value for status in UNFINISHED],
                                 [str(kind) for kind in keep]))

    def discard_waiting(self, job_ids: Collection[JobId], result: Mapping[str, Any]) -> int:
        with self._db.transaction() as conn:
            now = self._clock()
            # conditional on the status as it is when the row lock is taken: a job a worker just claimed stays
            return self._db.run(conn, """UPDATE {jobs}.jobs SET status = 'cancelled',
                fencing_token = fencing_token + CASE WHEN status = 'leased' THEN 1 ELSE 0 END,
                lease_owner = NULL, lease_expires_at = NULL, updated_at = %s, result = %s
                WHERE job_id = ANY(%s) AND (status IN ('queued', 'retry_wait', 'paused')
                    OR (status = 'leased' AND lease_expires_at <= %s))""",
                                (now, jsonb(dict(result)), list(job_ids), now))

    def cancel_jobs(self, job_ids: Collection[JobId], result: Mapping[str, Any] | None = None) -> int:
        with self._db.transaction() as conn:
            return self._db.run(conn, """UPDATE {jobs}.jobs SET status = 'cancelled',
                fencing_token = fencing_token + CASE WHEN status = 'leased' THEN 1 ELSE 0 END,
                lease_owner = NULL, lease_expires_at = NULL, updated_at = %s,
                result = COALESCE(%s::jsonb, result)
                WHERE job_id = ANY(%s) AND status = ANY(%s)""",
                                (self._clock(), jsonb(dict(result)) if result is not None else None, list(job_ids),
                                 [status.value for status in UNFINISHED]))
