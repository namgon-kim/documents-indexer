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
- Tool results are immutable per `tool_call_id`; turns are unique per `run_id`; both accept identical retries.
- Event ids increase by one per run. Without a token only recovery is allowed: the run must be finished,
  the event must carry a `dedupe_key` and repeat the confirmed result (`run.status`, `answer.completed`).
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from indexer.contract.common import Actor, ConversationId, RunId, ToolCallId
from indexer.contract.ingestion import Lease
from indexer.contract.runs import TERMINAL_RUN_STATUSES, ConversationState, Run, RunStatus, StopReason
from indexer.store.base import same_or_conflict
from indexer.store.errors import store_error

STATUS_TRANSITIONS = {
    RunStatus.QUEUED: {RunStatus.RUNNING},
    RunStatus.RUNNING: {RunStatus.ANSWERING},
    RunStatus.ANSWERING: {RunStatus.RUNNING},
}
RECOVERY_EVENTS = frozenset({"run.status", "answer.completed"})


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


def check_recovery_event(run: Run, answer: dict | None, event: str, data: dict, dedupe_key: str | None) -> None:
    """Contract 8.6: after the end, only missing events that repeat the confirmed result are added."""
    if run.status not in TERMINAL_RUN_STATUSES:
        raise store_error("STALE_WORKER", "events of a running run need the lease token")
    if dedupe_key is None or event not in RECOVERY_EVENTS:
        raise store_error("INVALID_REQUEST", "recovery events need a dedupe key and a terminal event kind")
    if event == "answer.completed" and (answer is None or data != answer):
        raise store_error("INVALID_REQUEST", "answer.completed must repeat the stored answer")
    if event == "run.status" and data.get("status") != run.status:
        raise store_error("INVALID_REQUEST", "run.status must repeat the final status")


def check_live_event(event: str) -> None:
    """The completion event follows the stored answer (8.6), so it is never sent while the run is open."""
    if event == "answer.completed":
        raise store_error("INVALID_REQUEST", "answer.completed is appended after finish_run stores the answer")


def same_event(existing: RunEvent | None, event: str, data: dict) -> int | None:
    if existing is None:
        return None
    same_or_conflict({"event": existing.event, "data": existing.data}, {"event": event, "data": data}, "event")
    return existing.event_id


def check_turn(run: Run | None, answer: dict | None, conversation_id: ConversationId, turn: dict,
               fencing_token: int | None, finished_token: int) -> None:
    """Turns are appended from a confirmed (finished) run result, idempotently (8.6)."""
    run = require_run(run)
    if run.request.conversation_id != conversation_id or turn.get("run_id") != run.run_id:
        raise store_error("INVALID_REQUEST", "turn and run belong to different conversations")
    if run.status not in TERMINAL_RUN_STATUSES:
        raise store_error("INVALID_REQUEST", "turns are appended after the run is finished")
    if fencing_token is not None and fencing_token != finished_token:
        raise store_error("STALE_WORKER", "token does not belong to the lease that finished the run")
    if turn.get("answer_status") != (answer or {}).get("answer_status"):
        raise store_error("INVALID_REQUEST", "turn answer_status must match the stored answer")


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
    def save_tool_result(self, run_id: RunId, result: dict, fencing_token: int) -> None: ...
    def get_tool_result(self, run_id: RunId, tool_call_id: ToolCallId) -> dict | None: ...
    def request_cancel(self, run_id: RunId, actor: Actor) -> Run: ...
    def finish_run(self, run_id: RunId, terminal_status: RunStatus, stop_reason: StopReason, answer: dict | None,
                   expected_state_version: int, fencing_token: int) -> Run: ...
    def get_answer(self, run_id: RunId) -> dict | None: ...
    def append_event(self, run_id: RunId, event: str, data: dict, fencing_token: int | None = None,
                     dedupe_key: str | None = None) -> int: ...
    def list_events(self, run_id: RunId, after_event_id: int = 0) -> list[RunEvent]: ...


class ConversationStore(Protocol):
    def create_conversation(self, conversation_id: ConversationId, owner: Actor) -> ConversationState:
        """Idempotent for the same owner."""
    def append_turn(self, conversation_id: ConversationId, turn: dict, fencing_token: int | None = None
                    ) -> ConversationState: ...
    def get_state(self, conversation_id: ConversationId) -> ConversationState | None: ...
