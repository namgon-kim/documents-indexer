"""Rules every store shares (contract 4.5), written once for the memory and PostgreSQL implementations.

- Worker writes: the lease `fencing_token` is checked at the write boundary (`lease.verify`) → `STALE_WORKER`.
- Content writes: the document's `deleted_at` is checked in the same write (`ensure_not_deleted`).
- Access: stores never judge access. List operations take an `AccessPredicate` built by `indexer.access`
  from the request's `AccessFilter` (contract 4.9, plan F-05) and only apply it.
- Idempotent records: writing the same id twice with the same content is a no-op (`same_or_conflict`).
"""
import base64
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Protocol

from indexer.contract.base import ContractModel
from indexer.contract.documents import Document
from indexer.store.errors import store_error

Clock = Callable[[], datetime]

# Built by indexer.access from AccessFilter (contract 4.9); True when the document may be listed.
AccessPredicate = Callable[[Document], bool]


def utc_now() -> datetime:
    return datetime.now(UTC)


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


def encode_cursor(after: str) -> str:
    return base64.urlsafe_b64encode(json.dumps({"after": after}).encode()).decode()


def decode_cursor(cursor: str | None) -> str | None:
    if cursor is None:
        return None
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor.encode()))["after"]
    except (ValueError, KeyError, TypeError) as error:
        raise store_error("INVALID_REQUEST", "cursor is invalid") from error
    if not isinstance(value, str):
        raise store_error("INVALID_REQUEST", "cursor is invalid")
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
