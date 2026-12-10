"""Circuit breaker, fixed per-provider concurrency cap and backoff (plan F-06, contract 1.10 rule 2).

Stage 1-A uses fixed values only. The cap is an upper bound, not a target (structure 4.2); adaptive
concurrency is a stage 5 optimization. Values are defaults until an operator setting is defined.
"""
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, TypeVar

import httpx

from indexer.deadline import DeadlineExceeded, model_remaining

T = TypeVar("T")


@dataclass
class _BreakerState:
    failures: int = 0
    opened_at: float | None = None
    trial: bool = False


@dataclass
class CircuitBreaker:
    """Opens after `failure_threshold` consecutive call failures; after `cooldown_seconds` one trial call is
    allowed (half open). A success closes it, a failure opens it again."""
    failure_threshold: int = 5
    cooldown_seconds: float = 30.0
    clock: Callable[[], float] = time.monotonic
    _states: dict[str, _BreakerState] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def is_open(self, key: str) -> bool:
        """True when a call must not be attempted now (the decision rules move to the next candidate)."""
        with self._lock:
            state = self._states.get(key)
            if state is None or state.opened_at is None:
                return False
            if self.clock() - state.opened_at < self.cooldown_seconds:
                return True
            return state.trial

    def acquire(self, key: str) -> Literal["refused", "call", "trial"]:
        """Permission for one call, taken atomically: `call` while closed, `trial` for the single half-open
        call after the cooldown, `refused` while open or while another trial runs. A `trial` must end with
        `success`, `failure` or `release` (the gateway does this in `finally`)."""
        with self._lock:
            state = self._states.get(key)
            if state is None or state.opened_at is None:
                return "call"
            if self.clock() - state.opened_at < self.cooldown_seconds or state.trial:
                return "refused"
            state.trial = True
            return "trial"

    def release(self, key: str) -> None:
        """End a trial without a verdict (an error that says nothing about the provider): the breaker stays
        open and the next call after the cooldown may try again."""
        with self._lock:
            state = self._states.get(key)
            if state is not None:
                state.trial = False

    def success(self, key: str) -> None:
        with self._lock:
            self._states.pop(key, None)

    def failure(self, key: str) -> None:
        with self._lock:
            state = self._states.setdefault(key, _BreakerState())
            state.failures += 1
            state.trial = False
            if state.opened_at is not None or state.failures >= self.failure_threshold:
                state.opened_at = self.clock()


def retry_after_seconds(error: Exception) -> float | None:
    if isinstance(error, httpx.HTTPStatusError):
        value = error.response.headers.get("retry-after", "")
        try:
            return max(0.0, float(value))
        except ValueError:
            return None
    return None


def is_throttled(error: Exception) -> bool:
    """429 and timeouts are retried with backoff; other errors are returned to the caller at once."""
    return isinstance(error, httpx.TimeoutException) or (
        isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429)


@dataclass
class ProviderLimiter:
    """Fixed cap on concurrent calls per provider connection, with exponential backoff on 429 or timeout."""
    max_concurrency: int = 4
    per_provider: dict[str, int] = field(default_factory=dict)
    attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0
    sleep: Callable[[float], None] = time.sleep
    _semaphores: dict[str, threading.BoundedSemaphore] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _semaphore(self, provider_id: str) -> threading.BoundedSemaphore:
        with self._lock:
            if provider_id not in self._semaphores:
                limit = self.per_provider.get(provider_id, self.max_concurrency)
                self._semaphores[provider_id] = threading.BoundedSemaphore(max(1, limit))
            return self._semaphores[provider_id]

    def run(self, provider_id: str, operation: Callable[[], T]) -> T:
        """`operation` in one of the provider's slots, retried with backoff when throttled. Inside a tool call or a
        run (`deadline.model_remaining`) the wait for a slot and every retry fit in the time left: a slot not
        free in time is `DeadlineExceeded` (#61 review R05)."""
        semaphore = self._semaphore(provider_id)
        for attempt in range(1, self.attempts + 1):
            left = model_remaining()
            acquired = semaphore.acquire(timeout=left) if left is not None else semaphore.acquire()
            if not acquired:
                raise DeadlineExceeded("no provider slot was free before the deadline")
            try:
                return operation()
            except Exception as error:
                if attempt == self.attempts or not is_throttled(error):
                    raise
                delay = retry_after_seconds(error)
                wait = min(self.max_delay, delay if delay is not None else self.base_delay * 2 ** (attempt - 1))
                left = model_remaining()
                if left is not None and wait >= left:  # no retry fits in the time left
                    raise
            finally:
                semaphore.release()
            # Sleep outside the semaphore so waiting calls do not hold the provider's slots.
            self.sleep(wait)
        raise AssertionError("unreachable")
