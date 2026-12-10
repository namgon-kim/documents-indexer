"""The deadline of the tool call in progress (contract 6.1 `ToolCall.deadline_ms`; plan A-01 step 8).

The tool executor sets it around one call (`call_deadline`); the bounded operations the call reaches read it and
apply the timeout their implementation supports: PostgreSQL `statement_timeout` (`store.db`), the Qdrant request
timeout (`search.vector_index`) and the embedding and reranking request timeouts (`model_gateway`). A context
variable carries it, so it never reaches another call, another thread or code outside a tool call (there nothing
changes). Work already sent to an external service is not cancelled; the executor drops a late result anyway.

A run also has an absolute deadline of its own (`run_deadline`, the end of its wall time, set by the run
controller around every step of the run; #61 review R05). It bounds the model work any step reaches, inside a
tool call or not — table cards, the re-check of a saved result, the check right before the answer: a model
request's timeout (`model_timeout`), the wait for a provider slot and its retries (`model_gateway.limits`) and
the wait for another caller's assessment (`security`). Store statements are bounded by the call deadline only,
so the run can still record how it ended after its deadline.
A leaf module: it imports only the contract.
"""
import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from indexer.contract.errors import Error, make_error

_DEADLINE: ContextVar[float | None] = ContextVar("indexer_call_deadline", default=None)
_RUN_DEADLINE: ContextVar[float | None] = ContextVar("indexer_run_deadline", default=None)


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


@contextmanager
def run_deadline(seconds: float) -> Iterator[None]:
    """Bound the model work reached inside the block by `seconds` from now (module doc); an enclosing run deadline
    that ends earlier is kept."""
    end = time.monotonic() + max(0.0, seconds)
    outer = _RUN_DEADLINE.get()
    token = _RUN_DEADLINE.set(end if outer is None else min(outer, end))
    try:
        yield
    finally:
        _RUN_DEADLINE.reset(token)


def model_remaining() -> float | None:
    """Seconds left (≥ 0) for model work: the earlier of the call's and the run's deadline; `None` outside both."""
    ends = [end for end in (_DEADLINE.get(), _RUN_DEADLINE.get()) if end is not None]
    return None if not ends else max(0.0, min(ends) - time.monotonic())


def model_expired() -> bool:
    left = model_remaining()
    return left is not None and left <= 0


def model_timeout(default: float) -> float:
    """A model request's timeout: `default`, but never more than `model_remaining` (raises when none is left)."""
    left = model_remaining()
    if left is None:
        return default
    if left <= 0:
        raise DeadlineExceeded("the run passed its deadline")
    return min(default, left)

