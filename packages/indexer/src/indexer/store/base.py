"""Rules every store shares (contract 4.5), written once for the memory and PostgreSQL implementations.

- Worker writes: the lease `fencing_token` is checked at the write boundary (`lease.verify`) → `STALE_WORKER`.
- Content writes: the document's `deleted_at` is checked in the same write (`ensure_not_deleted`).
- Access: stores never judge access. List operations take an `AccessPredicate` built by `indexer.access`
  from the request's `AccessFilter` (contract 4.9, plan F-05) and only apply it.
- Idempotent records: writing the same id twice with the same content is a no-op (`same_or_conflict`).
  PostgreSQL creation inserts with `ON CONFLICT DO NOTHING` and then compares the stored row, so two first
  inserts racing on a missing row end as one record or a conflict; updates compare a version in the `WHERE`.
- List cursors are bound to the operation and the caller's conditions (`cursor_binding`, contract 1.9).
"""
import base64
import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Protocol

from indexer.contract.base import ContractModel, canonical_hash
from indexer.contract.documents import Document
from indexer.store.errors import store_error

Clock = Callable[[], datetime]

# Built by indexer.access from AccessFilter (contract 4.9); True when the document may be listed.
AccessPredicate = Callable[[Document], bool]


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_uuid7() -> str:
    """UUIDv7 for server-made identifiers (contract 1.1): 48-bit Unix ms, version 7, variant 10, random rest."""
    random = int.from_bytes(os.urandom(10), "big")
    value = ((time.time_ns() // 1_000_000) & ((1 << 48) - 1)) << 80 | 0x7 << 76
    value |= (random >> 68) << 64 | 0b10 << 62 | random & ((1 << 62) - 1)
    return str(uuid.UUID(int=value))


class FaultHook(Protocol):
    """`tests.support.faults.FaultPlan` in tests: raises at a named point to simulate a crash."""

    def check(self, point: str) -> None: ...


class Transactional(Protocol):
    def transaction(self) -> Any: ...


def ensure_not_deleted(deleted_at: datetime | None, what: str = "document") -> None:
    """Contract 4.5/3.14: no new content or state is written for a deleted (or cancelled) document."""
    if deleted_at is not None:
        raise store_error("DOCUMENT_NOT_FOUND", f"{what} is deleted")


def _comparable(value: ContractModel | dict | None) -> Any:
    return value.model_dump(mode="json") if isinstance(value, ContractModel) else value


def same_or_conflict(existing: Any, candidate: Any, what: str) -> bool:
    """True when `existing` is already the same record (idempotent retry); raise when the content differs."""
    if existing is None:
        return False
    if _comparable(existing) == _comparable(candidate):
        return True
    raise store_error("INVALID_REQUEST", f"{what} already exists with different content")


def cursor_binding(operation: str, conditions: Any) -> str:
    """Fingerprint of what a list cursor was issued for (contract 1.9): the list operation and the caller's
    conditions (filters, the requester's access fingerprint, the snapshot id when the list reads one)."""
    return canonical_hash({"operation": operation, "conditions": conditions})


def encode_cursor(after: str, binding: str) -> str:
    return base64.urlsafe_b64encode(json.dumps({"after": after, "binding": binding}).encode()).decode()


def decode_cursor(cursor: str | None, binding: str) -> str | None:
    """The position after which the next page starts. `CURSOR_INVALID` for a malformed cursor or one issued
    for another operation, condition, requester or snapshot."""
    if cursor is None:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        value, issued_for = data["after"], data["binding"]
    except (ValueError, KeyError, TypeError) as error:
        raise store_error("CURSOR_INVALID", "cursor is invalid") from error
    if not isinstance(value, str) or issued_for != binding:
        raise store_error("CURSOR_INVALID", "cursor was issued for other conditions")
    return value


class MemoryDatabase:
    """In-memory counterpart of `db.Database`: one lock-serialized transaction with rollback on error.

    Tables map keys to immutable rows (frozen models, dataclasses or tuples), so a two-level copy is a
    full snapshot. Nested `transaction()` calls join the outer one, like the PostgreSQL implementation.
    """

    def __init__(self):
        self.tables: dict[str, dict] = {}
        self._lock = threading.RLock()
        self._depth = 0

    def table(self, name: str) -> dict:
        return self.tables.setdefault(name, {})

    @contextmanager
    def transaction(self) -> Iterator["MemoryDatabase"]:
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield self
                finally:
                    self._depth -= 1
                return
            snapshot = {name: dict(rows) for name, rows in self.tables.items()}
            self._depth = 1
            try:
                yield self
            except BaseException:
                self.tables = snapshot
                raise
            finally:
                self._depth = 0
