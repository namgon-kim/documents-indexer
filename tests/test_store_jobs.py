"""Contract 3.12 job queue (plan F-04 단계 3 범위, group 1 I-05) on memory and PostgreSQL stores."""
from datetime import timedelta

import pytest
from indexer.contract.errors import make_error
from indexer.contract.ingestion import ProcessingPause
from indexer.contract.jobs import JobKind, JobStatus
from indexer.store.errors import StoreError
from indexer.store.jobs.interface import JobFence, NewJob
from indexer.store.lease import RetryPolicy
from indexer.store.registration import register_document
from indexer.store.security.interface import assessment_target_key

from tests.support.contract_suite import implementations
from tests.support.store_data import ADMIN, USER, assessment, derived, meta
from tests.support.stores import memory_stores, postgres_stores

TTL = timedelta(minutes=1)
POLICY = RetryPolicy(base_delay=timedelta(seconds=10), max_attempts=2)


def _memory(request):
    from indexer.store.jobs.memory import MemoryJobStore

    stores = memory_stores(request)
    stores.jobs = MemoryJobStore(stores.db, clock=stores.clock.now)
    return stores


def _postgres(request):
    from indexer.store.jobs.postgres import PostgresJobStore

    stores = postgres_stores(request)
    stores.jobs = PostgresJobStore(stores.db, clock=stores.clock.now)
    return stores


stores = implementations(memory=_memory, postgres=_postgres)


def job(document_id="d1", key=None, kind=JobKind.INSPECT, priority=10, parent=None, **payload):
    return NewJob(kind, document_id, key or f"{kind}:{document_id}", priority, parent_job_id=parent, payload=payload)


@pytest.fixture
def s(stores):
    for document_id in ("d1", "d2"):
        register_document(stores.db, stores.documents, stores.security, meta(document_id))
    return stores


def test_3_12_idempotency_key_is_applied_once(s):
    first = s.jobs.enqueue(job(step=1))
    assert s.jobs.enqueue(job(step=1)).job_id == first.job_id
    with pytest.raises(StoreError) as error:
        s.jobs.enqueue(job(step=2))  # same key, other job
    assert error.value.code == "INVALID_REQUEST"
    assert [record.job_id for record in s.jobs.list_for_document("d1")] == [first.job_id]
    assert first.job.status == JobStatus.QUEUED and first.job.attempt_count == 0 and first.job.lease is None


def test_3_12_claim_orders_by_priority_then_fairness_between_documents(s):
    big = [s.jobs.enqueue(job("d1", f"big-{n}")) for n in range(3)]
    small = s.jobs.enqueue(job("d2", "small"))
    order = [s.jobs.claim(f"w{n}", TTL)[0].job_id for n in range(3)]
    # the document with fewer running jobs goes first, so d2's job is not starved behind d1's queue
    assert order == [big[0].job_id, small.job_id, big[1].job_id]
    urgent = s.jobs.enqueue(job("d1", "urgent", priority=99))
    assert s.jobs.claim("w9", TTL)[0].job_id == urgent.job_id  # priority before fairness
    assert s.jobs.claim("w9", TTL, kinds=[JobKind.EXTRACT]) is None  # queue filter
    assert s.jobs.claim("w9", TTL, kinds=[JobKind.INSPECT])[0].job_id == big[2].job_id


def test_3_12_lease_expiry_requeues_with_new_token_and_old_writer_is_stale(s):
    s.jobs.enqueue(job())
    record, fence = s.jobs.claim("w1", TTL)
    assert record.job.status == JobStatus.LEASED and record.job.lease.fencing_token == fence.fencing_token
    s.clock.advance(minutes=2)
    record2, fence2 = s.jobs.claim("w2", TTL)
    assert record2.job_id == record.job_id and fence2.fencing_token > fence.fencing_token
    assert record2.job.attempt_count == 2
    for late in (lambda: s.jobs.complete(fence), lambda: s.jobs.verify(fence)):
        with pytest.raises(StoreError) as error:
            late()
        assert error.value.code == "STALE_WORKER"
    assert s.jobs.complete(fence2, {"ok": True}).status == JobStatus.SUCCEEDED
    assert s.jobs.get(record.job_id).result == {"ok": True}


def test_3_12_retry_wait_backoff_then_permanent_failure(s):
    s.jobs.enqueue(job())
    _, fence = s.jobs.claim("w1", TTL)
    error = make_error("DEPENDENCY_UNAVAILABLE", "down")
    waiting = s.jobs.fail(fence, error, retryable=True, policy=POLICY)
    assert waiting.status == JobStatus.RETRY_WAIT and waiting.job.available_at is not None
    assert waiting.job.error.code == "DEPENDENCY_UNAVAILABLE"
    assert s.jobs.claim("w1", TTL) is None  # backoff not over
    s.clock.advance(seconds=11)
    _, fence = s.jobs.claim("w1", TTL)
    assert s.jobs.fail(fence, error, retryable=True, policy=POLICY).status == JobStatus.FAILED  # attempts used up
    s.jobs.enqueue(job(key="other"))
    _, fence = s.jobs.claim("w1", TTL)
    assert s.jobs.fail(fence, error, retryable=False, policy=POLICY).status == JobStatus.FAILED


def test_3_12_pause_resume_and_cancel_propagate_through_parent_jobs(s):
    parent = s.jobs.enqueue(job("d1", "p"))
    child = s.jobs.enqueue(job("d2", "c", parent=parent.job_id))  # e.g. a child document's job
    s.documents.set_pause("d1", ProcessingPause(requested_by=USER, requested_at=s.clock.now()))
    assert s.jobs.pause_document("d1") == 2
    assert {s.jobs.get(j.job_id).status for j in (parent, child)} == {JobStatus.PAUSED}
    late = s.jobs.enqueue(job("d1", "late"))
    assert late.status == JobStatus.PAUSED  # enqueued while the document is paused
    s.documents.set_pause("d1", None)
    assert s.jobs.resume_document("d1") == 3
    _, fence = s.jobs.claim("w1", TTL)
    assert s.jobs.cancel_document("d1") == 3
    assert {r.status for r in [*s.jobs.list_for_document("d1"), *s.jobs.list_for_document("d2")]} == {
        JobStatus.CANCELLED}
    with pytest.raises(StoreError) as error:  # the running worker's token is revoked at once
        s.jobs.complete(fence)
    assert error.value.code == "STALE_WORKER"
    assert s.jobs.claim("w1", TTL) is None


def test_3_12_lease_restrictions_pause_approval_and_deletion_except_delete_jobs(s):
    s.jobs.enqueue(job("d1", "work"))
    s.documents.set_pause("d1", ProcessingPause(requested_by=USER, requested_at=s.clock.now()))
    assert s.jobs.claim("w1", TTL) is None  # paused document: not leased (status may still be queued)
    s.documents.set_pause("d1", None)
    state = s.security.get_state("d1")
    recorded = assessment("a1", "d1", classification="sensitive")
    key = ("d1", assessment_target_key("d1", recorded.target))
    s.security.assessment_leases.ensure(key)
    lease = s.security.assessment_leases.acquire(key, "x", TTL)
    s.security.record_assessment(recorded, state.state_version, derived(state, recorded, "pending"),
                                 lease.fencing_token)
    assert s.jobs.claim("w1", TTL) is None  # approval pending: only deletion runs
    delete = s.jobs.enqueue(job("d1", "delete", kind=JobKind.DELETE_DOCUMENT))
    s.documents.mark_deleted("d1", ADMIN)
    record, _ = s.jobs.claim("w1", TTL)
    assert record.job_id == delete.job_id
    assert s.jobs.claim("w1", TTL) is None


def test_3_12_park_and_verify_fence(s):
    s.jobs.enqueue(job())
    _, fence = s.jobs.claim("w1", TTL)
    s.jobs.verify(fence)
    assert s.jobs.park(fence, JobStatus.QUEUED).status == JobStatus.QUEUED
    with pytest.raises(StoreError):
        s.jobs.verify(fence)
    with pytest.raises(StoreError) as error:
        s.jobs.verify(JobFence("missing", 1))
    assert error.value.code == "STALE_WORKER"
    with pytest.raises(ValueError):
        _, fence = s.jobs.claim("w1", TTL)
        s.jobs.park(fence, JobStatus.SUCCEEDED)
