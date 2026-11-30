"""In-memory RunStore and ConversationStore."""
import copy
from dataclasses import dataclass, replace
from datetime import timedelta

from indexer.contract.common import Actor, ConversationId, RunId, ToolCallId
from indexer.contract.ingestion import Lease
from indexer.contract.model_refs import ModelUsage
from indexer.contract.runs import (
    TERMINAL_RUN_STATUSES,
    ConversationState,
    ExecutionUsage,
    Run,
    RunCancelRequest,
    RunStatus,
    StopReason,
)
from indexer.store.base import Clock, MemoryDatabase, same_or_conflict, utc_now
from indexer.store.errors import store_error
from indexer.store.lease import MemoryLeases
from indexer.store.runs.interface import (
    RunEvent,
    build_turn,
    check_finish,
    check_ledger,
    check_live_dedupe_key,
    check_live_event,
    check_new_run,
    check_recovery_event,
    check_status_change,
    check_turn,
    matches_finalized,
    require_open,
    require_run,
    same_event,
    same_new_run,
)

RUNS = "runs.runs"
TOOL_RESULTS = "runs.tool_results"
EVENTS = "runs.events"
CONVERSATIONS = "runs.conversations"
TURNS = "runs.turns"


@dataclass(frozen=True)
class _Row:
    run: Run
    ledger: dict | None = None
    ledger_state_version: int = 0
    answer: dict | None = None


def _copy(value):
    return copy.deepcopy(value)


class MemoryRunStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock
        self.leases = MemoryLeases(db, RUNS, clock=clock, eligible=self._open)

    def _open(self, key) -> bool:
        row = self._db.table(RUNS).get(key[0])
        return row is not None and row.run.status not in TERMINAL_RUN_STATUSES

    def _row(self, run_id: RunId) -> _Row | None:
        return self._db.table(RUNS).get(run_id)

    def _view(self, row: _Row) -> Run:
        state = self.leases.current((row.run.run_id,))
        return row.run.model_copy(update={"lease": state.lease(self._clock()) if state else None})

    def _writable(self, run_id: RunId, fencing_token: int) -> _Row:
        row = self._row(run_id)
        require_open(row and row.run)
        self.leases.verify((run_id,), fencing_token)
        return row

    def create_run(self, run: Run) -> Run:
        with self._db.transaction():
            row = self._row(run.run_id)
            if not same_new_run(row and row.run, run):
                check_new_run(run)
                self._db.table(RUNS)[run.run_id] = _Row(run)
                self.leases.ensure((run.run_id,))
            return self._view(self._row(run.run_id))

    def get_run(self, run_id: RunId) -> Run | None:
        with self._db.transaction():
            row = self._row(run_id)
            return self._view(row) if row else None

    def acquire_lease(self, run_id: RunId, owner: str, ttl: timedelta) -> Lease:
        with self._db.transaction():
            row = self._row(run_id)
            require_open(row and row.run)
            lease = self.leases.acquire((run_id,), owner, ttl)
            if lease is None:
                raise store_error("RUN_LEASE_CONFLICT", "another runtime holds the run lease")
            return lease

    def claim_next(self, owner: str, ttl: timedelta) -> Run | None:
        with self._db.transaction():
            claimed = self.leases.claim_next(owner, ttl)
            return self._view(self._row(claimed[0][0])) if claimed else None

    def renew_lease(self, run_id: RunId, fencing_token: int, ttl: timedelta) -> Lease:
        with self._db.transaction():
            self._writable(run_id, fencing_token)
            return self.leases.renew((run_id,), fencing_token, ttl)

    def release_lease(self, run_id: RunId, fencing_token: int) -> None:
        with self._db.transaction():
            self.leases.release((run_id,), fencing_token)

    def set_status(self, run_id: RunId, status: RunStatus, fencing_token: int) -> Run:
        with self._db.transaction():
            row = self._writable(run_id, fencing_token)
            check_status_change(row.run, status)
            row = replace(row, run=row.run.model_copy(update={"status": status}))
            self._db.table(RUNS)[run_id] = row
            return self._view(row)

    def save_ledger(self, run_id: RunId, ledger: dict, expected_state_version: int, fencing_token: int) -> None:
        with self._db.transaction():
            row = self._writable(run_id, fencing_token)
            check_ledger(run_id, ledger, row.ledger_state_version, expected_state_version)
            self._db.table(RUNS)[run_id] = replace(row, ledger=_copy(ledger),
                                                   ledger_state_version=expected_state_version + 1)

    def record_usage(self, run_id: RunId, usage: ExecutionUsage, model_usages: list[ModelUsage],
                     fencing_token: int) -> Run:
        with self._db.transaction():
            row = self._writable(run_id, fencing_token)
            row = replace(row, run=row.run.model_copy(update={"usage": usage, "model_usages": list(model_usages)}))
            self._db.table(RUNS)[run_id] = row
            return self._view(row)

    def get_ledger(self, run_id: RunId) -> dict | None:
        with self._db.transaction():
            row = self._row(run_id)
            return _copy(row.ledger) if row else None

    def save_tool_result(self, run_id: RunId, result: dict, fencing_token: int) -> None:
        key = (run_id, result.get("tool_call_id"))
        with self._db.transaction():
            if same_or_conflict(self._db.table(TOOL_RESULTS).get(key), result, "tool result"):
                return
            self._writable(run_id, fencing_token)
            if not key[1]:
                raise store_error("INVALID_REQUEST", "tool result needs tool_call_id")
            self._db.table(TOOL_RESULTS)[key] = _copy(result)

    def get_tool_result(self, run_id: RunId, tool_call_id: ToolCallId) -> dict | None:
        with self._db.transaction():
            return _copy(self._db.table(TOOL_RESULTS).get((run_id, tool_call_id)))

    def request_cancel(self, run_id: RunId, actor: Actor) -> Run:
        with self._db.transaction():
            row = self._row(run_id)
            run = require_open(row and row.run)
            if run.cancel_requested is None:
                cancel = RunCancelRequest(requested_by=actor, requested_at=self._clock())
                row = replace(row, run=run.model_copy(update={"cancel_requested": cancel}))
                self._db.table(RUNS)[run_id] = row
            return self._view(row)

    def finish_run(self, run_id: RunId, terminal_status: RunStatus, stop_reason: StopReason, answer: dict | None,
                   expected_state_version: int, fencing_token: int) -> Run:
        with self._db.transaction():
            row = self._writable(run_id, fencing_token)
            if row.ledger_state_version != expected_state_version:
                raise store_error("STATE_VERSION_MISMATCH", "ledger state_version changed")
            check_finish(row.run, terminal_status, stop_reason, answer)
            run = row.run.model_copy(update={"status": terminal_status, "stop_reason": stop_reason,
                                             "finished_at": self._clock()})
            row = replace(row, run=run, answer=_copy(answer))
            self._db.table(RUNS)[run_id] = row
            self.leases.release((run_id,), fencing_token)
            return self._view(row)

    def get_answer(self, run_id: RunId) -> dict | None:
        with self._db.transaction():
            row = self._row(run_id)
            return _copy(row.answer) if row else None

    def append_event(self, run_id: RunId, event: str, data: dict, fencing_token: int | None = None,
                     dedupe_key: str | None = None) -> int:
        with self._db.transaction():
            row = self._row(run_id)
            require_run(row and row.run)
            events = [item for key, item in self._db.table(EVENTS).items() if key[0] == run_id]
            if fencing_token is None:
                dedupe_key = check_recovery_event(row.run, row.answer, row.ledger_state_version, event, data)
            else:
                check_live_dedupe_key(dedupe_key)
            existing = next((item for item in events if dedupe_key and item.dedupe_key == dedupe_key), None)
            known = same_event(existing, event, data)
            if known is not None:
                return known
            if fencing_token is not None:
                self._writable(run_id, fencing_token)
                check_live_event(event)
            event_id = max((item.event_id for item in events), default=0) + 1
            self._db.table(EVENTS)[(run_id, event_id)] = RunEvent(run_id, event_id, event, _copy(data), dedupe_key,
                                                                  self._clock())
            return event_id

    def list_events(self, run_id: RunId, after_event_id: int = 0) -> list[RunEvent]:
        with self._db.transaction():
            events = [_copy(item) for key, item in self._db.table(EVENTS).items()
                      if key[0] == run_id and key[1] > after_event_id]
            return sorted(events, key=lambda item: item.event_id)

    # used by the conversation store (same `runs` schema)
    def _finished(self, run_id: RunId) -> tuple[_Row | None, int]:
        state = self.leases.current((run_id,))
        return self._row(run_id), state.fencing_token if state else 0


class MemoryConversationStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock
        self._runs = MemoryRunStore(db, clock=clock)

    def _state(self, conversation_id: ConversationId) -> ConversationState | None:
        owner = self._db.table(CONVERSATIONS).get(conversation_id)
        if owner is None:
            return None
        turns = [_copy(turn) for turn in self._db.table(TURNS).get(conversation_id, ())]
        return ConversationState(conversation_id=conversation_id, owner=owner, turns=turns)

    def create_conversation(self, conversation_id: ConversationId, owner: Actor) -> ConversationState:
        with self._db.transaction():
            if not same_or_conflict(self._db.table(CONVERSATIONS).get(conversation_id), owner, "conversation"):
                self._db.table(CONVERSATIONS)[conversation_id] = owner
            return self._state(conversation_id)

    def append_turn(self, conversation_id: ConversationId, turn: dict, fencing_token: int | None = None
                    ) -> ConversationState:
        with self._db.transaction():
            if conversation_id not in self._db.table(CONVERSATIONS):
                raise store_error("RESOURCE_NOT_FOUND", "conversation does not exist")
            run_id = turn.get("run_id")
            row, token = self._runs._finished(run_id)
            run = check_turn(row and row.run, conversation_id, fencing_token, token)
            expected = build_turn(run, row.answer, row.ledger)
            matches_finalized(turn, expected)
            turn = expected
            turns = self._db.table(TURNS).get(conversation_id, ())
            existing = next((item for item in turns if item.get("run_id") == run_id), None)
            if not same_or_conflict(existing, turn, "conversation turn"):
                self._db.table(TURNS)[conversation_id] = (*turns, turn)
            return self._state(conversation_id)

    def get_state(self, conversation_id: ConversationId) -> ConversationState | None:
        with self._db.transaction():
            return self._state(conversation_id)
