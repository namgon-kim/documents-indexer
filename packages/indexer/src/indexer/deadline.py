"""The deadline of the tool call in progress (contract 6.1 `ToolCall.deadline_ms`; plan A-01 step 8).

The tool executor sets it around one call (`call_deadline`); the bounded operations the call reaches read it and
apply the timeout their implementation supports: PostgreSQL `statement_timeout` (`store.db`), the Qdrant request
timeout (`search.vector_index`) and the embedding and reranking request timeouts (`model_gateway`). A context
variable carries it, so it never reaches another call, another thread or code outside a tool call (there nothing
changes). Work already sent to an external service is not cancelled; the executor drops a late result anyway.
A leaf module: it imports only the contract.
"""
import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from indexer.contract.errors import Error, make_error

_DEADLINE: ContextVar[float | None] = ContextVar("indexer_call_deadline", default=None)


class DeadlineExceeded(Exception):
    """The call's deadline passed before or during a bounded operation (`DEADLINE_EXCEEDED`, 1.8 `timeout`)."""

    def __init__(self, message: str = "the tool call passed its deadline"):
        super().__init__(message)
        self.error: Error = make_error("DEADLINE_EXCEEDED", message)


@contextmanager
def call_deadline(seconds: float) -> Iterator[None]:
    """Bound the operations run inside the block by `seconds` from now (monotonic clock); reset afterwards."""
    token = _DEADLINE.set(time.monotonic() + max(0.0, seconds))
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining() -> float | None:
    """Seconds left (≥ 0) of the call in progress; `None` outside a tool call."""
    deadline = _DEADLINE.get()
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def expired() -> bool:
    left = remaining()
    return left is not None and left <= 0


def check() -> None:
    """Raise `DeadlineExceeded` when the call's deadline has passed (no-op outside a call)."""
    if expired():
        raise DeadlineExceeded()


def request_timeout(default: float) -> float:
    """A request timeout in seconds: `default`, but never more than the time left (raises when none is left)."""
    left = remaining()
    if left is None:
        return default
    if left <= 0:
        raise DeadlineExceeded()
    return min(default, left)


def whole_seconds() -> int | None:
    """The time left in whole seconds for services that take no fraction (Qdrant): rounded up, at least 1;
    `None` outside a call. Raises when no time is left."""
    left = remaining()
    if left is None:
        return None
    if left <= 0:
        raise DeadlineExceeded()
    return max(1, math.ceil(left))
