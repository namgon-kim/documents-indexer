"""Plan F-04 lease library: fencing tokens, expiry reclaim, retry backoff and SKIP LOCKED claims."""
from datetime import timedelta

import pytest
from indexer.store import lease as leases
from indexer.store.base import MemoryDatabase
from indexer.store.errors import StoreError
from indexer.store.lease import LeaseState, MemoryLeases, PostgresLeases, RetryPolicy
from indexer.store.security.postgres import ASSESSMENT_LEASES

from tests.support.contract_suite import implementations
from tests.support.faults import FakeClock
from tests.support.stores import postgres_database

TTL = timedelta(seconds=30)
KEY = ("d1", "target")


def memory_leases(request):
    clock = FakeClock()
    return MemoryLeases(MemoryDatabase(), "t", create_missing=True, clock=clock.now), clock


def postgres_leases(request):
    clock = FakeClock()
    return PostgresLeases(postgres_database(request), ASSESSMENT_LEASES, clock=clock.now), clock


backend = implementations(memory=memory_leases, postgres=postgres_leases)


def test_f04_grant_increments_token_and_blocks_others(backend):
    store, clock = backend
    first = store.acquire(KEY, "w1", TTL)
    assert first.fencing_token == 1 and first.owner == "w1"
    assert store.acquire(KEY, "w2", TTL) is None
    clock.advance(seconds=31)
    second = store.acquire(KEY, "w2", TTL)
    assert second.fencing_token == 2
    with pytest.raises(StoreError) as caught:
        store.renew(KEY, first.fencing_token, TTL)
    assert caught.value.code == "STALE_WORKER"


def test_f04_heartbeat_and_release(backend):
    store, clock = backend
    lease = store.acquire(KEY, "w1", TTL)
    clock.advance(seconds=20)
    assert store.renew(KEY, lease.fencing_token, TTL).expires_at == clock.now() + TTL
    clock.advance(seconds=20)
    store.release(KEY, lease.fencing_token)
    assert store.current(KEY).owner is None
    assert store.acquire(KEY, "w2", TTL).fencing_token == lease.fencing_token + 1


def test_f04_reclaim_expired_invalidates_the_token(backend):
    store, clock = backend
    lease = store.acquire(KEY, "w1", TTL)
    assert store.reclaim_expired() == 0
    clock.advance(minutes=1)
    assert store.reclaim_expired() == 1
    state = store.current(KEY)
    assert state.owner is None and state.fencing_token == lease.fencing_token + 1


def test_f04_retry_backoff_then_permanent_failure(backend):
    store, clock = backend
    policy = RetryPolicy(base_delay=timedelta(seconds=10), factor=2, max_delay=timedelta(seconds=15),
                         max_attempts=3)
    delays = []
    for _ in range(3):
        lease = store.acquire(KEY, "w1", TTL)
        retry_at = store.fail_attempt(KEY, lease.fencing_token, policy)
        delays.append(retry_at and (retry_at - clock.now()).total_seconds())
        if retry_at:
            assert store.acquire(KEY, "w1", TTL) is None  # not before available_at
            clock.now_value = retry_at
    assert delays == [10, 15, None]
    clock.advance(days=365)
    assert store.acquire(KEY, "w1", TTL) is None


def test_f04_claim_next_skips_held_rows(backend):
    store, _ = backend
    store.ensure(("d1", "a"))
    store.ensure(("d1", "b"))
    first = store.claim_next("w1", TTL)
    second = store.claim_next("w2", TTL)
    assert {first[0], second[0]} == {("d1", "a"), ("d1", "b")}
    assert store.claim_next("w3", TTL) is None


def test_f04_idempotency_key_applies_once():
    assert leases.apply_once(None, {"a": 1}, "job") is False
    assert leases.apply_once({"a": 1}, {"a": 1}, "job") is True
    with pytest.raises(StoreError):
        leases.apply_once({"a": 1}, {"a": 2}, "job")


def test_f04_verify_rejects_expired_and_foreign_tokens():
    clock = FakeClock()
    state = leases.grant(LeaseState(), "w1", TTL, clock.now())
    leases.verify(state, state.fencing_token, clock.now())
    for token, now in ((state.fencing_token + 1, clock.now()), (state.fencing_token, clock.advance(seconds=30))):
        with pytest.raises(StoreError):
            leases.verify(state, token, now)


@pytest.mark.postgres
def test_f04_postgres_skip_locked_does_not_wait_for_a_locked_row(request):
    clock = FakeClock()
    db = postgres_database(request)
    store = PostgresLeases(db, ASSESSMENT_LEASES, clock=clock.now)
    store.ensure(KEY)
    other = type(db).from_url(request.getfixturevalue("pg_dsn"), schema_prefix=db.schema_prefix, max_size=1)
    try:
        with other.transaction() as conn:  # another worker holds the row lock
            other.run(conn, "SELECT 1 FROM {security}.assessment_leases WHERE document_id = %s FOR UPDATE", ("d1",))
            assert store.acquire(KEY, "w1", TTL) is None
            assert store.claim_next("w1", TTL) is None
        assert store.acquire(KEY, "w1", TTL).fencing_token == 1
    finally:
        other.close()
