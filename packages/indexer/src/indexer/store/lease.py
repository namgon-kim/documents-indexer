"""Lease, fencing token, idempotency and retry backoff (plan F-04, contract 3.12·4.5·8.6).

One library for every leased row. 1-A uses it for `Run` leases (`runs.runs`) and security assessment leases
(`security.assessment_leases`); the stage 3 `Job` queue uses the same functions on `jobs.jobs`.

It lives in `store` (plan 2.1 has no runtime package for it) because the token is checked at the store's
write boundary (contract 4.5, "작업자 쪽 확인만으로 늦은 쓰기를 막았다고 보지 않는다") and stores must not
import upper modules.

Rules
- Every grant increments `fencing_token`, so a token never comes back after a lease changes hands.
  Reclaiming an expired lease also increments it (3.12 `leased → queued`).
- Heartbeats, releases and result writes succeed only with the current token of an unexpired lease;
  otherwise `STALE_WORKER`. A store calls `verify` inside the same transaction as its write.
- Candidates are taken with `FOR UPDATE SKIP LOCKED`; no lock is held while a model or parser runs.
- `RetryPolicy` turns an attempt count into the next `available_at` or a permanent failure.
"""
from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from indexer.contract.ingestion import Lease
from indexer.store.base import Clock, MemoryDatabase, same_or_conflict, utc_now
from indexer.store.db import Database
from indexer.store.errors import store_error


@dataclass(frozen=True)
class LeaseState:
    owner: str | None = None
    expires_at: datetime | None = None
    fencing_token: int = 0
    attempt_count: int = 0
    available_at: datetime | None = None

    def held(self, now: datetime) -> bool:
        return self.owner is not None and self.expires_at is not None and self.expires_at > now

    def lease(self, now: datetime) -> Lease | None:
        if not self.held(now):
            return None
        return Lease(owner=self.owner, expires_at=self.expires_at, fencing_token=self.fencing_token)


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff; `max_attempts` attempts in total, then permanent failure."""
    base_delay: timedelta = timedelta(seconds=5)
    factor: float = 2.0
    max_delay: timedelta = timedelta(minutes=10)
    max_attempts: int = 5

    def next_available_at(self, attempt_count: int, now: datetime) -> datetime | None:
        if attempt_count >= self.max_attempts:
            return None
        delay = self.base_delay * (self.factor ** max(attempt_count - 1, 0))
        return now + min(delay, self.max_delay)


# Pure transitions shared by the memory and PostgreSQL backends.


def grant(state: LeaseState, owner: str, ttl: timedelta, now: datetime) -> LeaseState | None:
    if state.held(now) or (state.available_at is not None and state.available_at > now):
        return None
    return replace(state, owner=owner, expires_at=now + ttl, fencing_token=state.fencing_token + 1,
                   attempt_count=state.attempt_count + 1, available_at=None)


def verify(state: LeaseState | None, fencing_token: int, now: datetime) -> None:
    if state is None or not state.held(now) or state.fencing_token != fencing_token:
        raise store_error("STALE_WORKER", "the lease for this write is no longer held by the caller")


def renew(state: LeaseState, fencing_token: int, ttl: timedelta, now: datetime) -> LeaseState:
    verify(state, fencing_token, now)
    return replace(state, expires_at=now + ttl)


def release(state: LeaseState, fencing_token: int, now: datetime) -> LeaseState:
    verify(state, fencing_token, now)
    return replace(state, owner=None, expires_at=None)


def reclaim(state: LeaseState, now: datetime) -> LeaseState | None:
    """An expired lease returns to the queue with a new token; None when there is nothing to reclaim."""
    if state.owner is None or state.held(now):
        return None
    return replace(state, owner=None, expires_at=None, fencing_token=state.fencing_token + 1)


# `available_at` of a row whose attempts are exhausted: never granted again until its owner resets it.
NEVER = datetime.max.replace(tzinfo=UTC)


def fail_attempt(state: LeaseState, fencing_token: int, policy: RetryPolicy, now: datetime
                 ) -> tuple[LeaseState, datetime | None]:
    """Release after a failed attempt. Returns the new state and the retry time (None = permanent failure,
    which the owning store records as its own status, e.g. `JobStatus.failed`)."""
    verify(state, fencing_token, now)
    retry_at = policy.next_available_at(state.attempt_count, now)
    return replace(state, owner=None, expires_at=None, available_at=retry_at or NEVER), retry_at


def apply_once(existing: Any, candidate: Any, what: str) -> bool:
    """Idempotency key rule (3.12): True when this key was already applied with the same content."""
    return same_or_conflict(existing, candidate, what)


Key = tuple[Hashable, ...]


class Leases(Protocol):
    """Lease operations on one table. `key` is the row's primary key values in order."""

    def acquire(self, key: Key, owner: str, ttl: timedelta) -> Lease | None: ...
    def claim_next(self, owner: str, ttl: timedelta) -> tuple[Key, Lease] | None: ...
    def renew(self, key: Key, fencing_token: int, ttl: timedelta) -> Lease: ...
    def release(self, key: Key, fencing_token: int) -> None: ...
    def reclaim_expired(self) -> int: ...
    def fail_attempt(self, key: Key, fencing_token: int, policy: RetryPolicy) -> datetime | None: ...
    def current(self, key: Key) -> LeaseState | None: ...


class MemoryLeases:
    """Leases kept beside the memory tables. `eligible(key)` mirrors the PostgreSQL `eligible_sql`."""

    def __init__(self, db: MemoryDatabase, table: str, *, eligible: Callable[[Key], bool] = lambda key: True,
                 create_missing: bool = False, clock: Clock = utc_now):
        self._db, self._table, self._eligible, self._create = db, f"lease:{table}", eligible, create_missing
        self._clock = clock

    def _rows(self) -> dict:
        return self._db.table(self._table)

    def ensure(self, key: Key) -> None:
        with self._db.transaction():
            self._rows().setdefault(key, LeaseState())

    def current(self, key: Key) -> LeaseState | None:
        with self._db.transaction():
            return self._rows().get(key)

    def verify(self, key: Key, fencing_token: int) -> None:
        with self._db.transaction():
            verify(self._rows().get(key), fencing_token, self._clock())

    def acquire(self, key: Key, owner: str, ttl: timedelta) -> Lease | None:
        with self._db.transaction():
            if self._create:
                self._rows().setdefault(key, LeaseState())
            state = self._rows().get(key)
            if state is None or not self._eligible(key):
                return None
            now = self._clock()
            granted = grant(state, owner, ttl, now)
            if granted is None:
                return None
            self._rows()[key] = granted
            return granted.lease(now)

    def claim_next(self, owner: str, ttl: timedelta) -> tuple[Key, Lease] | None:
        with self._db.transaction():
            for key in sorted(self._rows(), key=repr):
                lease = self.acquire(key, owner, ttl)
                if lease:
                    return key, lease
            return None

    def _update(self, key: Key, change) -> Any:
        with self._db.transaction():
            state = self._rows().get(key)
            if state is None:
                raise store_error("STALE_WORKER", "the lease for this write is no longer held by the caller")
            result = change(state, self._clock())
            new_state = result[0] if isinstance(result, tuple) else result
            self._rows()[key] = new_state
            return result

    def renew(self, key: Key, fencing_token: int, ttl: timedelta) -> Lease:
        now = self._clock()
        return self._update(key, lambda state, at: renew(state, fencing_token, ttl, at)).lease(now)

    def release(self, key: Key, fencing_token: int) -> None:
        self._update(key, lambda state, at: release(state, fencing_token, at))

    def fail_attempt(self, key: Key, fencing_token: int, policy: RetryPolicy) -> datetime | None:
        return self._update(key, lambda state, at: fail_attempt(state, fencing_token, policy, at))[1]

    def reclaim_expired(self) -> int:
        with self._db.transaction():
            count = 0
            for key, state in list(self._rows().items()):
                reclaimed = reclaim(state, self._clock())
                if reclaimed:
                    self._rows()[key] = reclaimed
                    count += 1
            return count


@dataclass(frozen=True)
class LeaseTable:
    """A table holding the lease columns `lease_owner, lease_expires_at, fencing_token, attempt_count,
    available_at`. `name` uses schema tokens (`{runs}.runs`); `eligible_sql` limits new grants."""
    name: str
    key_columns: Sequence[str]
    eligible_sql: str = "TRUE"
    create_missing: bool = False


_COLUMNS = "lease_owner, lease_expires_at, fencing_token, attempt_count, available_at"


def _state(row: dict) -> LeaseState:
    return LeaseState(row["lease_owner"], row["lease_expires_at"], row["fencing_token"], row["attempt_count"],
                      row["available_at"])


class PostgresLeases:
    def __init__(self, db: Database, table: LeaseTable, *, clock: Clock = utc_now):
        self._db, self._table, self._clock = db, table, clock
        self._where = " AND ".join(f"{column} = %s" for column in table.key_columns)

    def _load(self, conn, key: Key, *, lock: str = "FOR UPDATE", eligible: bool = False) -> LeaseState | None:
        extra = f" AND ({self._table.eligible_sql})" if eligible else ""
        row = self._db.one(conn, f"SELECT {_COLUMNS} FROM {self._table.name} WHERE {self._where}{extra} {lock}",
                           tuple(key))
        return _state(row) if row else None

    def _store(self, conn, key: Key, state: LeaseState) -> None:
        self._db.run(conn, f"""UPDATE {self._table.name} SET lease_owner = %s, lease_expires_at = %s,
            fencing_token = %s, attempt_count = %s, available_at = %s WHERE {self._where}""",
                     (state.owner, state.expires_at, state.fencing_token, state.attempt_count, state.available_at,
                      *key))

    def ensure(self, key: Key) -> None:
        columns = ", ".join(self._table.key_columns)
        with self._db.transaction() as conn:
            self._db.run(conn, f"""INSERT INTO {self._table.name} ({columns})
                VALUES ({", ".join(["%s"] * len(key))}) ON CONFLICT DO NOTHING""", tuple(key))

    def current(self, key: Key) -> LeaseState | None:
        with self._db.transaction() as conn:
            return self._load(conn, key, lock="")

    def verify(self, conn, key: Key, fencing_token: int) -> None:
        """Lock the leased row in the caller's transaction and check the token there (write boundary)."""
        verify(self._load(conn, key), fencing_token, self._clock())

    def acquire(self, key: Key, owner: str, ttl: timedelta) -> Lease | None:
        if self._table.create_missing:
            self.ensure(key)
        with self._db.transaction() as conn:
            state = self._load(conn, key, lock="FOR UPDATE SKIP LOCKED", eligible=True)
            now = self._clock()
            granted = grant(state, owner, ttl, now) if state else None
            if granted is None:
                return None
            self._store(conn, key, granted)
            return granted.lease(now)

    def claim_next(self, owner: str, ttl: timedelta) -> tuple[Key, Lease] | None:
        keys = ", ".join(self._table.key_columns)
        now = self._clock()
        with self._db.transaction() as conn:
            row = self._db.one(conn, f"""SELECT {keys}, {_COLUMNS} FROM {self._table.name}
                WHERE ({self._table.eligible_sql}) AND (lease_owner IS NULL OR lease_expires_at <= %s)
                AND (available_at IS NULL OR available_at <= %s)
                ORDER BY available_at NULLS FIRST, {keys} LIMIT 1 FOR UPDATE SKIP LOCKED""", (now, now))
            if row is None:
                return None
            key = tuple(row[column] for column in self._table.key_columns)
            granted = grant(_state(row), owner, ttl, now)
            if granted is None:
                return None
            self._store(conn, key, granted)
            return key, granted.lease(now)

    def _update(self, key: Key, change) -> Any:
        with self._db.transaction() as conn:
            state = self._load(conn, key)
            if state is None:
                raise store_error("STALE_WORKER", "the lease for this write is no longer held by the caller")
            result = change(state, self._clock())
            self._store(conn, key, result[0] if isinstance(result, tuple) else result)
            return result

    def renew(self, key: Key, fencing_token: int, ttl: timedelta) -> Lease:
        now = self._clock()
        return self._update(key, lambda state, at: renew(state, fencing_token, ttl, at)).lease(now)

    def release(self, key: Key, fencing_token: int) -> None:
        self._update(key, lambda state, at: release(state, fencing_token, at))

    def fail_attempt(self, key: Key, fencing_token: int, policy: RetryPolicy) -> datetime | None:
        return self._update(key, lambda state, at: fail_attempt(state, fencing_token, policy, at))[1]

    def reclaim_expired(self) -> int:
        """Return expired leases to the queue and invalidate their tokens in one statement."""
        with self._db.transaction() as conn:
            return self._db.run(conn, f"""UPDATE {self._table.name} SET lease_owner = NULL,
                lease_expires_at = NULL, fencing_token = fencing_token + 1
                WHERE lease_owner IS NOT NULL AND lease_expires_at <= %s""", (self._clock(),))
