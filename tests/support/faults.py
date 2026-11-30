"""Fault injection helpers for lease expiry, worker crashes and late writes (plan F-12, 4장 결함 주입)."""
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta


class InjectedFault(RuntimeError):
    """Raised at a named point to simulate a crash or provider failure."""


@dataclass
class FaultPlan:
    """Code under test calls `check(point)`; the test decides which points fail and how many times."""
    failures: dict[str, int] = field(default_factory=dict)
    hits: list[str] = field(default_factory=list)

    def fail(self, point: str, times: int = 1) -> "FaultPlan":
        self.failures[point] = self.failures.get(point, 0) + times
        return self

    def check(self, point: str) -> None:
        self.hits.append(point)
        if self.failures.get(point, 0) > 0:
            self.failures[point] -= 1
            raise InjectedFault(point)


@dataclass
class FakeClock:
    """Deterministic clock for lease expiry and retry backoff."""
    now_value: datetime = field(default_factory=lambda: datetime(2026, 1, 1, tzinfo=UTC))

    def now(self) -> datetime:
        return self.now_value

    def advance(self, **delta) -> datetime:
        self.now_value += timedelta(**delta)
        return self.now_value
