"""PostgreSQL RunStore and ConversationStore (schema `runs`)."""
from datetime import timedelta

from indexer.contract.common import Actor, ConversationId, RunId, ToolCallId
from indexer.contract.ingestion import Lease
from indexer.contract.model_refs import ModelUsage
from indexer.contract.runs import (
    ConversationState,
    ExecutionUsage,
    Run,
    RunCancelRequest,
    RunStatus,
    StopReason,
)
from indexer.store.base import Clock, same_or_conflict, utc_now
from indexer.store.db import Database, jsonb
from indexer.store.errors import store_error
from indexer.store.lease import LeaseState, LeaseTable, PostgresLeases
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

RUN_LEASES = LeaseTable("{runs}.runs", ("run_id",), eligible_sql="status NOT IN ('completed', 'cancelled', 'failed')")


class PostgresRunStore:
    def __init__(self, db: Database, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock
        self.leases = PostgresLeases(db, RUN_LEASES, clock=clock)

    def _row(self, conn, run_id: str, *, lock: str = "") -> dict | None:
        return self._db.one(conn, f"SELECT * FROM {{runs}}.runs WHERE run_id = %s {lock}", (run_id,))

    def _run(self, row: dict | None) -> Run | None:
        if row is None:
            return None
        state = LeaseState(row["lease_owner"], row["lease_expires_at"], row["fencing_token"], row["attempt_count"],
                           row["available_at"])
        lease = state.lease(self._clock())
        return Run.model_validate({
            "run_id": row["run_id"], "request": row["request"], "snapshot_id": row["snapshot_id"],
            "status": row["status"], "stop_reason": row["stop_reason"], "limits": row["limits"],
            "usage": row["usage"], "model_usages": row["model_usages"],
            "lease": lease.to_contract() if lease else None, "cancel_requested": row["cancel_requested"],
            "contract_version": row["contract_version"], "started_at": row["started_at"],
            "finished_at": row["finished_at"]})

    def _writable(self, conn, run_id: str, fencing_token: int) -> dict:
        row = self._row(conn, run_id, lock="FOR UPDATE")
        require_open(self._run(row))
        self.leases.verify(conn, (run_id,), fencing_token)
        return row

    def create_run(self, run: Run) -> Run:
        with self._db.transaction() as conn:
            if not same_new_run(self._run(self._row(conn, run.run_id)), run):
                check_new_run(run)
                inserted = self._db.run(conn, """INSERT INTO {runs}.runs (run_id, conversation_id, request,
                    snapshot_id, status, stop_reason, limits, usage, model_usages, cancel_requested, contract_version,
                    started_at, finished_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (run_id) DO NOTHING""",
                                        (run.run_id, run.request.conversation_id, jsonb(run.request.to_contract()),
                                         run.snapshot_id, run.status.value, None, jsonb(run.limits.to_contract()),
                                         jsonb(run.usage.to_contract()),
                                         jsonb([usage.to_contract() for usage in run.model_usages]),
                                         jsonb(run.cancel_requested and run.cancel_requested.to_contract()),
                                         run.contract_version, run.started_at, None))
                if not inserted:  # a concurrent create won: same content is this run, other content a conflict
                    same_new_run(self._run(self._row(conn, run.run_id)), run)
            return self._run(self._row(conn, run.run_id))

    def get_run(self, run_id: RunId) -> Run | None:
        with self._db.transaction() as conn:
            return self._run(self._row(conn, run_id))

    def acquire_lease(self, run_id: RunId, owner: str, ttl: timedelta) -> Lease:
        with self._db.transaction() as conn:
            require_open(self._run(self._row(conn, run_id)))
            lease = self.leases.acquire((run_id,), owner, ttl)
            if lease is None:
                raise store_error("RUN_LEASE_CONFLICT", "another runtime holds the run lease")
            return lease

    def claim_next(self, owner: str, ttl: timedelta) -> Run | None:
        with self._db.transaction() as conn:
            claimed = self.leases.claim_next(owner, ttl)
            return self._run(self._row(conn, claimed[0][0])) if claimed else None

    def renew_lease(self, run_id: RunId, fencing_token: int, ttl: timedelta) -> Lease:
        with self._db.transaction() as conn:
            self._writable(conn, run_id, fencing_token)
            return self.leases.renew((run_id,), fencing_token, ttl)

    def release_lease(self, run_id: RunId, fencing_token: int) -> None:
        self.leases.release((run_id,), fencing_token)

    def set_status(self, run_id: RunId, status: RunStatus, fencing_token: int) -> Run:
        with self._db.transaction() as conn:
            check_status_change(self._run(self._writable(conn, run_id, fencing_token)), status)
            self._db.run(conn, "UPDATE {runs}.runs SET status = %s WHERE run_id = %s", (status.value, run_id))
            return self._run(self._row(conn, run_id))

    def save_ledger(self, run_id: RunId, ledger: dict, expected_state_version: int, fencing_token: int) -> None:
        with self._db.transaction() as conn:
            row = self._writable(conn, run_id, fencing_token)
            check_ledger(run_id, ledger, row["ledger_state_version"], expected_state_version)
            self._db.run(conn, "UPDATE {runs}.runs SET ledger = %s, ledger_state_version = %s WHERE run_id = %s",
                         (jsonb(ledger), expected_state_version + 1, run_id))

    def record_usage(self, run_id: RunId, usage: ExecutionUsage, model_usages: list[ModelUsage],
                     fencing_token: int) -> Run:
        with self._db.transaction() as conn:
            self._writable(conn, run_id, fencing_token)
            self._db.run(conn, "UPDATE {runs}.runs SET usage = %s, model_usages = %s WHERE run_id = %s",
                         (jsonb(usage.to_contract()), jsonb([item.to_contract() for item in model_usages]), run_id))
            return self._run(self._row(conn, run_id))

    def get_ledger(self, run_id: RunId) -> dict | None:
        with self._db.transaction() as conn:
            row = self._row(conn, run_id)
            return row["ledger"] if row else None

    def save_tool_result(self, run_id: RunId, result: dict, fencing_token: int) -> None:
        tool_call_id = result.get("tool_call_id")
        with self._db.transaction() as conn:
            if same_or_conflict(self._tool_result(conn, run_id, tool_call_id), result, "tool result"):
                return
            self._writable(conn, run_id, fencing_token)
            if not tool_call_id:
                raise store_error("INVALID_REQUEST", "tool result needs tool_call_id")
            if not self._db.run(conn, """INSERT INTO {runs}.tool_results (run_id, tool_call_id, result, recorded_at)
                    VALUES (%s, %s, %s, %s) ON CONFLICT (run_id, tool_call_id) DO NOTHING""",
                                (run_id, tool_call_id, jsonb(result), self._clock())):
                same_or_conflict(self._tool_result(conn, run_id, tool_call_id), result, "tool result")

    def _tool_result(self, conn, run_id: str, tool_call_id: str | None) -> dict | None:
        row = self._db.one(conn, "SELECT result FROM {runs}.tool_results WHERE run_id = %s AND tool_call_id = %s",
                           (run_id, tool_call_id))
        return row["result"] if row else None

    def get_tool_result(self, run_id: RunId, tool_call_id: ToolCallId) -> dict | None:
        with self._db.transaction() as conn:
            return self._tool_result(conn, run_id, tool_call_id)

    def request_cancel(self, run_id: RunId, actor: Actor) -> Run:
        with self._db.transaction() as conn:
            run = require_open(self._run(self._row(conn, run_id, lock="FOR UPDATE")))
            if run.cancel_requested is None:
                cancel = RunCancelRequest(requested_by=actor, requested_at=self._clock())
                self._db.run(conn, "UPDATE {runs}.runs SET cancel_requested = %s WHERE run_id = %s",
                             (jsonb(cancel.to_contract()), run_id))
            return self._run(self._row(conn, run_id))

    def finish_run(self, run_id: RunId, terminal_status: RunStatus, stop_reason: StopReason, answer: dict | None,
                   expected_state_version: int, fencing_token: int) -> Run:
        with self._db.transaction() as conn:
            row = self._writable(conn, run_id, fencing_token)
            if row["ledger_state_version"] != expected_state_version:
                raise store_error("STATE_VERSION_MISMATCH", "ledger state_version changed")
            check_finish(self._run(row), terminal_status, stop_reason, answer)
            self._db.run(conn, """UPDATE {runs}.runs SET status = %s, stop_reason = %s, finished_at = %s, answer = %s,
                lease_owner = NULL, lease_expires_at = NULL WHERE run_id = %s""",
                         (terminal_status.value, stop_reason.value, self._clock(), jsonb(answer), run_id))
            return self._run(self._row(conn, run_id))

    def get_answer(self, run_id: RunId) -> dict | None:
        with self._db.transaction() as conn:
            row = self._row(conn, run_id)
            return row["answer"] if row else None

    def append_event(self, run_id: RunId, event: str, data: dict, fencing_token: int | None = None,
                     dedupe_key: str | None = None) -> int:
        with self._db.transaction() as conn:
            row = self._row(conn, run_id, lock="FOR UPDATE")  # serializes event ids of the run
            run = require_run(self._run(row))
            if fencing_token is None:
                dedupe_key = check_recovery_event(run, row["answer"], row["ledger_state_version"], event, data)
            else:
                check_live_dedupe_key(dedupe_key)
            existing = self._db.one(conn, "SELECT * FROM {runs}.events WHERE run_id = %s AND dedupe_key = %s",
                                    (run_id, dedupe_key)) if dedupe_key else None
            known = same_event(_event(existing) if existing else None, event, data)
            if known is not None:
                return known
            if fencing_token is not None:
                self._writable(conn, run_id, fencing_token)
                check_live_event(event)
            next_id = self._db.one(conn, "SELECT COALESCE(MAX(event_id), 0) + 1 AS id FROM {runs}.events "
                                         "WHERE run_id = %s", (run_id,))["id"]
            self._db.run(conn, """INSERT INTO {runs}.events (run_id, event_id, event, data, dedupe_key, created_at)
                VALUES (%s, %s, %s, %s, %s, %s)""", (run_id, next_id, event, jsonb(data), dedupe_key, self._clock()))
            return next_id

    def list_events(self, run_id: RunId, after_event_id: int = 0) -> list[RunEvent]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, "SELECT * FROM {runs}.events WHERE run_id = %s AND event_id > %s "
                                      "ORDER BY event_id", (run_id, after_event_id))
            return [_event(row) for row in rows]


def _event(row: dict) -> RunEvent:
    return RunEvent(row["run_id"], row["event_id"], row["event"], row["data"], row["dedupe_key"], row["created_at"])


class PostgresConversationStore:
    def __init__(self, db: Database, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock
        self._runs = PostgresRunStore(db, clock=clock)

    def _state(self, conn, conversation_id: str) -> ConversationState | None:
        row = self._db.one(conn, "SELECT owner FROM {runs}.conversations WHERE conversation_id = %s",
                           (conversation_id,))
        if row is None:
            return None
        turns = self._db.all(conn, "SELECT turn FROM {runs}.turns WHERE conversation_id = %s ORDER BY position",
                             (conversation_id,))
        return ConversationState(conversation_id=conversation_id, owner=row["owner"],
                                 turns=[turn["turn"] for turn in turns])

    def create_conversation(self, conversation_id: ConversationId, owner: Actor) -> ConversationState:
        with self._db.transaction() as conn:
            self._db.run(conn, """INSERT INTO {runs}.conversations (conversation_id, owner, created_at)
                VALUES (%s, %s, %s) ON CONFLICT (conversation_id) DO NOTHING""",
                         (conversation_id, jsonb(owner.to_contract()), self._clock()))
            row = self._db.one(conn, "SELECT owner FROM {runs}.conversations WHERE conversation_id = %s",
                               (conversation_id,))
            same_or_conflict(Actor.model_validate(row["owner"]), owner, "conversation")
            return self._state(conn, conversation_id)

    def append_turn(self, conversation_id: ConversationId, turn: dict, fencing_token: int | None = None
                    ) -> ConversationState:
        with self._db.transaction() as conn:
            if self._db.one(conn, "SELECT 1 FROM {runs}.conversations WHERE conversation_id = %s FOR UPDATE",
                            (conversation_id,)) is None:
                raise store_error("RESOURCE_NOT_FOUND", "conversation does not exist")
            run_id = turn.get("run_id")
            row = self._runs._row(conn, run_id, lock="FOR SHARE")
            run = check_turn(self._runs._run(row), conversation_id, fencing_token, row["fencing_token"] if row else 0)
            expected = build_turn(run, row["answer"], row["ledger"])
            matches_finalized(turn, expected)
            turn = expected
            existing = self._db.one(conn, "SELECT turn FROM {runs}.turns WHERE run_id = %s", (run_id,))
            if not same_or_conflict(existing and existing["turn"], turn, "conversation turn"):
                self._db.run(conn, """INSERT INTO {runs}.turns (conversation_id, position, run_id, turn, created_at)
                    SELECT %s, COALESCE(MAX(position), 0) + 1, %s, %s, %s FROM {runs}.turns
                    WHERE conversation_id = %s""",
                             (conversation_id, run_id, jsonb(turn), self._clock(), conversation_id))
            return self._state(conn, conversation_id)

    def get_state(self, conversation_id: ConversationId) -> ConversationState | None:
        with self._db.transaction() as conn:
            return self._state(conn, conversation_id)
