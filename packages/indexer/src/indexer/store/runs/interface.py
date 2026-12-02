import json

"""RunStore and ConversationStore (contract 4.5, 7.8, 8.1, 8.6, 10.3; plan F-09 store part, F-04 Run lease).

The ledger (`EvidenceLedger` 7.7), tool results (`ToolResult` 6.1), the answer (`Answer` 9.1), conversation
turns (`ConversationTurn` 7.8) and event data (10.3) are stored as contract-shaped JSON objects until their
contract types are implemented; the store checks only the keys its rules need (`run_id`, `state_version`,
`tool_call_id`, `answer_status`).

Rules
- Every result write of a running run needs the current Run lease token (`STALE_WORKER` otherwise).
- A finished run (`completed`, `cancelled`, `failed`) takes no further results, finishes or cancel requests
  (`RUN_ALREADY_FINISHED`).
- `save_ledger` and `finish_run` compare the ledger `state_version` (`STATE_VERSION_MISMATCH`).
- `finish_run` writes status, stop reason, answer and `finished_at` and releases the lease in one
  transaction. A confirmed cancel request is never overwritten by `completed` (`RUN_CANCEL_REQUESTED`).
- Tool results are immutable per `tool_call_id`; both accept identical retries.
- Event ids increase by one per run. Live events need the lease token; a caller `dedupe_key` makes their
  retries idempotent. Without a token only post-finish recovery is allowed (8.6): the run must be finished
  and the event must be one of the final events (`run.status`, `answer.completed`) carrying exactly the
  finalized result. The store keys each final event by run and event kind (`final_event_key`), so whatever
  the caller passes, a finished run gets each final event at most once and never with other content.
- Turns are built by the store from the finished run (`build_turn`): question from the request, answer
  status, clarifications and citation ids from the stored answer, focus from the finalized ledger. One turn
  per `run_id`; appending it again returns the stored state.
"""
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from indexer.contract.base import canonical_hash
from indexer.contract.common import Actor, ConversationId, RunId, ToolCallId
from indexer.contract.ingestion import Lease
from indexer.contract.model_refs import ModelUsage
from indexer.contract.runs import (
    TERMINAL_RUN_STATUSES,
    ConversationState,
    ExecutionUsage,
    Run,
    RunStatus,
    StopReason,
)
from indexer.store.base import same_or_conflict
from indexer.store.errors import store_error

STATUS_TRANSITIONS = {
    RunStatus.QUEUED: {RunStatus.RUNNING},
    RunStatus.RUNNING: {RunStatus.ANSWERING},
    RunStatus.ANSWERING: {RunStatus.RUNNING},
}


@dataclass(frozen=True)
class RunEvent:
    run_id: RunId
    event_id: int
    event: str
    data: dict[str, Any]
    dedupe_key: str | None
    created_at: datetime


def require_run(run: Run | None) -> Run:
    if run is None:
        raise store_error("RUN_NOT_FOUND", "run does not exist")
    return run


def require_open(run: Run | None) -> Run:
    run = require_run(run)
    if run.status in TERMINAL_RUN_STATUSES:
        raise store_error("RUN_ALREADY_FINISHED", "run is already finished")
    return run


def check_new_run(run: Run) -> None:
    if run.status != RunStatus.QUEUED or run.lease is not None or run.finished_at is not None:
        raise store_error("INVALID_REQUEST", "a new run starts queued without a lease")
    if run.request.run_id != run.run_id:
        raise store_error("INVALID_REQUEST", "run request belongs to another run")


def check_status_change(run: Run, status: RunStatus) -> None:
    if status not in STATUS_TRANSITIONS.get(run.status, set()):
        raise store_error("INVALID_REQUEST", f"run cannot move from {run.status} to {status}")


def check_ledger(run_id: RunId, ledger: dict, current_version: int, expected_state_version: int) -> None:
    if current_version != expected_state_version:
        raise store_error("STATE_VERSION_MISMATCH", "ledger state_version changed")
    if ledger.get("run_id") != run_id or ledger.get("state_version") != expected_state_version + 1:
        raise store_error("INVALID_REQUEST", "ledger must belong to the run and advance state_version by one")


def check_finish(run: Run, terminal_status: RunStatus, stop_reason: StopReason, answer: dict | None) -> None:
    if terminal_status not in TERMINAL_RUN_STATUSES:
        raise store_error("INVALID_REQUEST", "finish_run needs a terminal status")
    if run.cancel_requested is not None and terminal_status == RunStatus.COMPLETED:
        raise store_error("RUN_CANCEL_REQUESTED", "a confirmed cancel request is not overwritten by completion")
    if (terminal_status == RunStatus.CANCELLED) != (stop_reason == StopReason.CANCELLED):
        raise store_error("INVALID_REQUEST", "cancelled runs stop with stop_reason = cancelled")
    if terminal_status == RunStatus.COMPLETED and answer is None:
        raise store_error("INVALID_REQUEST", "a completed run has an answer")
    if terminal_status == RunStatus.FAILED and answer is not None:
        raise store_error("INVALID_REQUEST", "a failed run has no answer")
    if answer is not None and (answer.get("run_id") != run.run_id or answer.get("stop_reason") != stop_reason):
        raise store_error("INVALID_REQUEST", "answer must belong to the run and carry its stop_reason")


FINAL_EVENT_PREFIX = "final:"


def final_event_key(event: str) -> str:
    """Idempotency key of a post-finish event; unique per run in the event table."""
    return f"{FINAL_EVENT_PREFIX}{event}"


def check_live_dedupe_key(dedupe_key: str | None) -> None:
    """Caller keys of live events must not use the store's namespace for post-finish events (8.6), or a live
    event could take the key recovery relies on."""
    if dedupe_key is not None and dedupe_key.startswith(FINAL_EVENT_PREFIX):
        raise store_error("INVALID_REQUEST", f"dedupe keys starting with {FINAL_EVENT_PREFIX!r} are reserved")


def final_event_data(run: Run, answer: dict | None, ledger_state_version: int, event: str) -> dict:
    """The only content a finished run's `event` may carry (8.6, 10.3)."""
    if run.status not in TERMINAL_RUN_STATUSES:
        raise store_error("STALE_WORKER", "events of a running run need the lease token")
    if event == "run.status":
        return {"status": RunStatus(run.status).value, "state_version": ledger_state_version}
    if event == "answer.completed" and answer is not None:
        return answer
    raise store_error("INVALID_REQUEST", "a finished run only takes its final run.status and answer.completed")


def check_recovery_event(run: Run, answer: dict | None, ledger_state_version: int, event: str, data: dict) -> str:
    """Contract 8.6: after the end, only missing events that repeat the confirmed result are added.
    Returns the store-derived idempotency key."""
    if data != final_event_data(run, answer, ledger_state_version, event):
        raise store_error("INVALID_REQUEST", f"{event} must repeat the finalized result")
    return final_event_key(event)


def check_live_event(event: str) -> None:
    """The completion event follows the stored answer (8.6), so it is never sent while the run is open."""
    if event == "answer.completed":
        raise store_error("INVALID_REQUEST", "answer.completed is appended after finish_run stores the answer")


def same_event(existing: RunEvent | None, event: str, data: dict) -> int | None:
    if existing is None:
        return None
    same_or_conflict({"event": existing.event, "data": existing.data}, {"event": event, "data": data}, "event")
    return existing.event_id


RUN_CREATION_FIELDS = frozenset({"run_id", "request", "snapshot_id", "limits", "contract_version", "started_at"})


def same_new_run(existing: Run | None, run: Run) -> bool:
    """True when `existing` was created from the same content (an idempotent `create_run` retry, even after the
    run has started); `INVALID_REQUEST` when the id is taken by another run."""
    if existing is None:
        return False
    return same_or_conflict(existing.model_dump(mode="json", include=RUN_CREATION_FIELDS),
                            run.model_dump(mode="json", include=RUN_CREATION_FIELDS), "run")


def _unique(values: Iterable[Any]) -> list[Any]:
    seen, result = set(), []
    for value in values:
        key = canonical_hash(value)
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def turn_focus(ledger: dict | None) -> dict:
    """`ConversationTurn.focus` (7.8) from the finalized ledger: the conditions of its goals and the entities
    and elements its goals confirmed (`Goal.outputs`). Read as contract-shaped JSON until the 7.2 types land."""
    goals = (ledger or {}).get("goals") or []
    outputs = [output for goal in goals for output in goal.get("outputs") or []]
    conditions = {}
    for goal in goals:
        for condition in goal.get("conditions") or []:
            conditions.setdefault(condition.get("condition_id"), condition)
    return {"entity_ids": _unique(entity for output in outputs for entity in output.get("entity_ids") or []),
            "element_refs": _unique(ref for output in outputs for ref in output.get("element_refs") or []),
            "conditions": list(conditions.values())}


def build_turn(run: Run, answer: dict | None, ledger: dict | None) -> dict:
    """`ConversationTurn` (7.8) of a finished run, built only from what the run stored (8.6)."""
    answer = answer or {}
    return {"run_id": run.run_id, "question": run.request.question,
            "answer_status": answer.get("answer_status"), "focus": turn_focus(ledger),
            "clarifications": answer.get("clarifications") or [],
            "citations": [citation["citation_id"] for citation in answer.get("citations") or []]}


def matches_finalized(turn: dict, expected: dict) -> None:
    """Reject caller content that differs from the finalized run (8.6)."""
    if json.loads(json.dumps(turn, default=str)) != json.loads(json.dumps(expected, default=str)):
        raise store_error("INVALID_REQUEST", "turn does not match the finalized run")


def check_turn(run: Run | None, conversation_id: ConversationId, fencing_token: int | None,
               finished_token: int) -> Run:
    """Turns are appended from a confirmed (finished) run result, idempotently (8.6)."""
    run = require_run(run)
    if run.request.conversation_id != conversation_id:
        raise store_error("INVALID_REQUEST", "the run belongs to another conversation")
    if run.status not in TERMINAL_RUN_STATUSES:
        raise store_error("INVALID_REQUEST", "turns are appended after the run is finished")
    if fencing_token is not None and fencing_token != finished_token:
        raise store_error("STALE_WORKER", "token does not belong to the lease that finished the run")
    return run


class RunStore(Protocol):
    def create_run(self, run: Run) -> Run: ...
    def get_run(self, run_id: RunId) -> Run | None: ...
    def acquire_lease(self, run_id: RunId, owner: str, ttl: timedelta) -> Lease:
        """`RUN_LEASE_CONFLICT` while another runtime holds an unexpired lease."""
    def claim_next(self, owner: str, ttl: timedelta) -> Run | None:
        """Lease the next unfinished run without a live lease (`run-worker`, plan 2.3)."""
    def renew_lease(self, run_id: RunId, fencing_token: int, ttl: timedelta) -> Lease: ...
    def release_lease(self, run_id: RunId, fencing_token: int) -> None: ...
    def set_status(self, run_id: RunId, status: RunStatus, fencing_token: int) -> Run:
        """Non-terminal transitions of 8.1 (`queued → running ⇄ answering`); terminal ones use `finish_run`."""
    def save_ledger(self, run_id: RunId, ledger: dict, expected_state_version: int, fencing_token: int) -> None: ...
    def get_ledger(self, run_id: RunId) -> dict | None: ...
    def record_usage(self, run_id: RunId, usage: ExecutionUsage, model_usages: list[ModelUsage],
                     fencing_token: int) -> Run:
        """Execution usage (8.2) and the model calls made outside actions (8.1 `model_usages`) of the running
        run, under its lease."""
    def save_tool_result(self, run_id: RunId, result: dict, fencing_token: int) -> None: ...
    def get_tool_result(self, run_id: RunId, tool_call_id: ToolCallId) -> dict | None: ...
    def request_cancel(self, run_id: RunId, actor: Actor) -> Run: ...
    def finish_run(self, run_id: RunId, terminal_status: RunStatus, stop_reason: StopReason, answer: dict | None,
                   expected_state_version: int, fencing_token: int) -> Run: ...
    def get_answer(self, run_id: RunId) -> dict | None: ...
    def append_event(self, run_id: RunId, event: str, data: dict, fencing_token: int | None = None,
                     dedupe_key: str | None = None) -> int:
        """With a token: a live event of the running run (`dedupe_key` dedupes its retries). Without: recovery
        of a finished run's final event, keyed by the store (`final_event_key`); `dedupe_key` is not used. A caller key with the reserved
        `final:` prefix is `INVALID_REQUEST`."""
    def list_events(self, run_id: RunId, after_event_id: int = 0) -> list[RunEvent]: ...


class ConversationStore(Protocol):
    def create_conversation(self, conversation_id: ConversationId, owner: Actor) -> ConversationState:
        """Idempotent for the same owner."""
    def append_turn(self, conversation_id: ConversationId, turn: dict, fencing_token: int | None = None
                    ) -> ConversationState:
        """Contract 4.5. `turn` must equal the turn derived from the finished run's stored result
        (`build_turn`, 8.6); otherwise INVALID_REQUEST. One turn per run; an identical retry adds nothing."""
    def get_state(self, conversation_id: ConversationId) -> ConversationState | None: ...
