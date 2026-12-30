"""Operator settings of the question runtime (contract 8.2, 13.1; plan 3장 결정 대기 항목).

The numbers are operator settings, not product constants: the defaults below only make a development setup run
and are to be replaced by measured values (`ExecutionLimits`, the `no_progress` batch count, the assist and
answer input budgets). A request cannot change them.
"""
from dataclasses import dataclass, field
from datetime import timedelta

from indexer.contract.runs import ExecutionLimits


def default_limits() -> ExecutionLimits:
    return ExecutionLimits(max_logical_depth=4, max_actions=40, max_tool_calls=30, max_model_calls=12,
                           max_model_tokens=200_000, max_wall_time_ms=180_000, max_parallel_actions=4,
                           max_retries_per_action=1)


@dataclass(frozen=True)
class AgentSettings:
    limits: ExecutionLimits = field(default_factory=default_limits)
    no_progress_batches: int = 2  # consecutive batches without progress before `no_progress` (8.5)
    lease_ttl: timedelta = timedelta(minutes=2)
    view_budget_bytes: int = 24_000  # evidence given to one assist call (6.2)
    answer_budget_bytes: int = 48_000  # evidence given to answer generation
    search_limit: int = 10  # ranked results per search call (≤ 20, 5.3)
    exact_limit: int = 20  # exact-match hits per page
    model_timeout_seconds: float = 60.0
    max_answer_attempts: int = 2  # answer assembly rounds (a required claim removed reopens the search once)
    # wall time kept for answer generation: exploration stops this much before the run's wall-time limit, so what
    # was settled is still answered (at most a third of the limit)
    answer_reserve_seconds: float = 60.0
    history_turns: int = 6  # previous turns given to goal analysis (each ≤ 4000 chars, 7.8)
