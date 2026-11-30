"""Execution limits accounting (contract 8.2): amounts are reserved before work starts and settled once when it
ends (succeeded, failed or cancelled); the remaining amount is `limit − used − reserved`. Wall time is measured
from the run start; the logical depth is checked when the plan is registered (`goal_analysis`)."""
from dataclasses import dataclass, field

from indexer.contract.runs import ExecutionLimits, ExecutionUsage

KEYS = ("max_logical_depth", "max_actions", "max_tool_calls", "max_model_calls", "max_model_tokens",
        "max_wall_time_ms", "max_parallel_actions", "max_retries_per_action")


def _zero() -> dict[str, int]:
    return dict.fromkeys(KEYS, 0)


@dataclass
class Budget:
    limits: ExecutionLimits
    used: dict[str, int] = field(default_factory=_zero)
    reserved: dict[str, int] = field(default_factory=_zero)

    @classmethod
    def of(cls, limits: ExecutionLimits, usage: ExecutionUsage) -> "Budget":
        # Reservations of a previous runtime ended with it: on resume they are released, not carried over.
        return cls(limits, usage.used.model_dump(), _zero())

    def remaining(self, key: str) -> int:
        return getattr(self.limits, key) - self.used[key] - self.reserved[key]

    def reserve(self, **amounts: int) -> bool:
        if any(self.remaining(key) < amount for key, amount in amounts.items()):
            return False
        for key, amount in amounts.items():
            self.reserved[key] += amount
        return True

    def settle(self, **amounts: int) -> None:
        """End a reservation: the reserved amounts become used (or the actual amounts given)."""
        for key, amount in amounts.items():
            self.reserved[key] = max(0, self.reserved[key] - amount)
            self.used[key] += amount

    def add(self, **amounts: int) -> None:
        for key, amount in amounts.items():
            self.used[key] += amount

    def remaining_limits(self) -> ExecutionLimits:
        return ExecutionLimits(**{key: max(0, self.remaining(key)) for key in KEYS})

    def usage(self) -> ExecutionUsage:
        return ExecutionUsage(used=ExecutionLimits(**self.used), reserved=ExecutionLimits(**self.reserved))
