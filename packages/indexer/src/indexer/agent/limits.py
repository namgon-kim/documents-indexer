"""Execution limits accounting (contract 8.2): amounts are reserved before work starts and settled once when it
ends (succeeded, failed or cancelled); the remaining amount is `limit − used − reserved`. A model call reserves
one call and the remaining model tokens before it starts (the runtime bounds its generation by them) and settles
the tokens the provider counted. Wall time is measured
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

    def settle(self, used: dict[str, int] | None = None, **amounts: int) -> None:
        """End a reservation once: the reserved `amounts` are released and become used, or the actual amount in
        `used` when it differs from the reservation (the model tokens a provider counted, 8.2)."""
        for key, amount in amounts.items():
            self.reserved[key] = max(0, self.reserved[key] - amount)
            self.used[key] += (used or {}).get(key, amount)

    def release(self, **amounts: int) -> None:
        """Drop a reservation whose work never started (nothing was used)."""
        for key, amount in amounts.items():
            self.reserved[key] = max(0, self.reserved[key] - amount)

    def add(self, **amounts: int) -> None:
        for key, amount in amounts.items():
            self.used[key] += amount

    def remaining_limits(self) -> ExecutionLimits:
        return ExecutionLimits(**{key: max(0, self.remaining(key)) for key in KEYS})

    def usage(self) -> ExecutionUsage:
        return ExecutionUsage(used=ExecutionLimits(**self.used), reserved=ExecutionLimits(**self.reserved))
