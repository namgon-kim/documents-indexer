"""Contract 4.5 / 8.6 RunStore and 7.8 ConversationStore with the F-04 Run lease, on memory and PostgreSQL."""
import threading
from datetime import timedelta

import pytest
from indexer.contract.runs import RunStatus, StopReason
from indexer.store.errors import StoreError

from tests.support.contract_suite import implementations
from tests.support.store_data import USER, answer, ledger, run
from tests.support.stores import memory_stores, postgres_stores

stores = implementations(memory=memory_stores, postgres=postgres_stores)
TTL = timedelta(minutes=1)


def code(call, *args, **kwargs):
    with pytest.raises(StoreError) as caught:
        call(*args, **kwargs)
    return caught.value.code


def started(stores, run_id="r1", conversation_id=None):
    stores.runs.create_run(run(run_id, conversation_id))
    lease = stores.runs.acquire_lease(run_id, "rt1", TTL)
    stores.runs.set_status(run_id, RunStatus.RUNNING, lease.fencing_token)
    return lease


def complete(stores, lease, run_id="r1", version=0):
    return stores.runs.finish_run(run_id, RunStatus.COMPLETED, StopReason.GOALS_RESOLVED, answer(run_id), version,
                                  lease.fencing_token)


def test_8_1_create_and_get_run(stores):
    created = stores.runs.create_run(run())
    assert created == run() and stores.runs.get_run("r1") == created
    assert stores.runs.create_run(run()) == created  # idempotent
    assert stores.runs.get_run("missing") is None


def test_8_6_lease_is_exclusive_until_expiry(stores):
    lease = started(stores)
    assert stores.runs.get_run("r1").lease == lease and stores.runs.get_run("r1").status == "running"
    assert code(stores.runs.acquire_lease, "r1", "rt2", TTL) == "RUN_LEASE_CONFLICT"
    stores.clock.advance(seconds=30)
    renewed = stores.runs.renew_lease("r1", lease.fencing_token, TTL)
    assert renewed.expires_at == stores.clock.now() + TTL
    stores.clock.advance(minutes=2)
    assert stores.runs.get_run("r1").lease is None
    taken = stores.runs.acquire_lease("r1", "rt2", TTL)
    assert taken.fencing_token == lease.fencing_token + 1


def test_8_6_ledger_compare_and_swap(stores):
    lease = started(stores)
    stores.runs.save_ledger("r1", ledger(version=1), 0, lease.fencing_token)
    assert stores.runs.get_ledger("r1") == ledger(version=1)
    assert code(stores.runs.save_ledger, "r1", ledger(version=2), 0, lease.fencing_token) == "STATE_VERSION_MISMATCH"
    stores.runs.save_ledger("r1", ledger(version=2), 1, lease.fencing_token)
    assert code(stores.runs.save_ledger, "r1", ledger(version=4), 2, lease.fencing_token) == "INVALID_REQUEST"


def test_f04_expired_run_lease_rejects_late_writes(stores):
    lease = started(stores)
    stores.clock.advance(minutes=2)
    new = stores.runs.claim_next("rt2", TTL)
    assert new.lease.owner == "rt2"
    assert code(stores.runs.save_ledger, "r1", ledger(), 0, lease.fencing_token) == "STALE_WORKER"
    assert code(stores.runs.save_tool_result, "r1", {"tool_call_id": "t1"}, lease.fencing_token) == "STALE_WORKER"
    assert code(complete, stores, lease) == "STALE_WORKER"
    assert stores.runs.get_ledger("r1") is None and stores.runs.get_run("r1").status == "running"
    stores.runs.save_ledger("r1", ledger(), 0, new.lease.fencing_token)


def test_6_1_tool_results_are_immutable_and_idempotent(stores):
    lease = started(stores)
    result = {"tool_call_id": "t1", "tool": "search", "outcome": "empty", "performed": {}, "elapsed_ms": 3}
    stores.runs.save_tool_result("r1", result, lease.fencing_token)
    stores.runs.save_tool_result("r1", dict(result), lease.fencing_token)
    assert stores.runs.get_tool_result("r1", "t1") == result
    assert code(stores.runs.save_tool_result, "r1", result | {"elapsed_ms": 4}, lease.fencing_token) == "INVALID_REQUEST"


def test_8_6_finish_run_records_status_answer_and_releases_lease(stores):
    lease = started(stores)
    stores.clock.advance(seconds=5)
    finished = complete(stores, lease)
    assert finished.status == "completed" and finished.stop_reason == "goals_resolved"
    assert finished.finished_at == stores.clock.now() and finished.lease is None
    assert stores.runs.get_answer("r1") == answer()


def test_8_7_finished_run_rejects_late_finish_cancel_and_results(stores):
    lease = started(stores)
    complete(stores, lease)
    assert code(complete, stores, lease) == "RUN_ALREADY_FINISHED"
    assert code(stores.runs.request_cancel, "r1", USER) == "RUN_ALREADY_FINISHED"
    assert code(stores.runs.save_tool_result, "r1", {"tool_call_id": "t9"}, lease.fencing_token) == "RUN_ALREADY_FINISHED"
    assert code(stores.runs.acquire_lease, "r1", "rt2", TTL) == "RUN_ALREADY_FINISHED"
    assert stores.runs.claim_next("rt2", TTL) is None
    assert stores.runs.get_run("r1").status == "completed" and stores.runs.get_answer("r1") == answer()


def test_8_5_cancel_request_is_not_overwritten_by_completion(stores):
    lease = started(stores)
    cancelled = stores.runs.request_cancel("r1", USER)
    assert cancelled.cancel_requested.requested_by == USER
    assert stores.runs.request_cancel("r1", USER) == cancelled  # repeated request keeps the first
    assert code(complete, stores, lease) == "RUN_CANCEL_REQUESTED"
    finished = stores.runs.finish_run("r1", RunStatus.CANCELLED, StopReason.CANCELLED, None, 0, lease.fencing_token)
    assert finished.status == "cancelled" and stores.runs.get_answer("r1") is None


def test_8_6_cancel_and_finish_race_leaves_one_final_result(stores):
    lease = started(stores)
    barrier, outcomes = threading.Barrier(2), {}

    def attempt(name, call):
        barrier.wait()
        try:
            call()
            outcomes[name] = "ok"
        except StoreError as error:
            outcomes[name] = error.code

    threads = [threading.Thread(target=attempt, args=("finish", lambda: complete(stores, lease))),
               threading.Thread(target=attempt, args=("cancel", lambda: stores.runs.request_cancel("r1", USER)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    final = stores.runs.get_run("r1")
    if outcomes["finish"] == "ok":
        assert outcomes["cancel"] == "RUN_ALREADY_FINISHED" and final.status == "completed"
        assert final.cancel_requested is None and stores.runs.get_answer("r1") == answer()
    else:
        assert outcomes == {"finish": "RUN_CANCEL_REQUESTED", "cancel": "ok"} and final.status == "running"
        stores.runs.finish_run("r1", RunStatus.CANCELLED, StopReason.CANCELLED, None, 0, lease.fencing_token)
        assert stores.runs.get_run("r1").status == "cancelled"


def test_8_6_finish_checks_ledger_version_and_answer_shape(stores):
    lease = started(stores)
    stores.runs.save_ledger("r1", ledger(), 0, lease.fencing_token)
    assert code(complete, stores, lease, version=0) == "STATE_VERSION_MISMATCH"
    assert code(stores.runs.finish_run, "r1", RunStatus.FAILED, StopReason.INTERNAL_ERROR, answer(), 1,
                lease.fencing_token) == "INVALID_REQUEST"
    assert code(stores.runs.finish_run, "r1", RunStatus.RUNNING, StopReason.GOALS_RESOLVED, None, 1,
                lease.fencing_token) == "INVALID_REQUEST"
    complete(stores, lease, version=1)


def test_10_3_event_ids_increase_and_recovery_is_idempotent(stores):
    lease = started(stores)
    first = stores.runs.append_event("r1", "run.status", {"status": "running", "state_version": 0},
                                     lease.fencing_token)
    second = stores.runs.append_event("r1", "run.action", {"action_id": "x"}, lease.fencing_token)
    assert (first, second) == (1, 2)
    assert code(stores.runs.append_event, "r1", "answer.completed", answer(), None, "answer") == "STALE_WORKER"
    assert code(stores.runs.append_event, "r1", "answer.completed", answer(), lease.fencing_token) == "INVALID_REQUEST"
    complete(stores, lease)
    assert code(stores.runs.append_event, "r1", "run.action", {}, lease.fencing_token) == "RUN_ALREADY_FINISHED"
    recovered = stores.runs.append_event("r1", "answer.completed", answer(), dedupe_key="answer.completed")
    assert stores.runs.append_event("r1", "answer.completed", answer(), dedupe_key="answer.completed") == recovered
    assert code(stores.runs.append_event, "r1", "answer.completed", answer(status="partial"), None,
                "answer.completed.2") == "INVALID_REQUEST"
    assert [event.event_id for event in stores.runs.list_events("r1", after_event_id=1)] == [2, 3]


def test_7_8_turn_is_appended_once_from_a_finished_run(stores):
    stores.conversations.create_conversation("cv1", USER)
    lease = started(stores, conversation_id="cv1")
    turn = {"run_id": "r1", "question": "q", "answer_status": "answered",
            "focus": {"entity_ids": [], "element_refs": [], "conditions": []}, "clarifications": [], "citations": []}
    assert code(stores.conversations.append_turn, "cv1", turn) == "INVALID_REQUEST"  # run not finished
    complete(stores, lease)
    stores.conversations.append_turn("cv1", turn, lease.fencing_token)
    state = stores.conversations.append_turn("cv1", turn)  # recovery retry
    assert state.turns == [turn] and state.owner == USER
    assert code(stores.conversations.append_turn, "cv1", turn | {"answer_status": None}) == "INVALID_REQUEST"
    stores.conversations.create_conversation("cv2", USER)
    assert code(stores.conversations.append_turn, "cv2", turn | {"question": "other"}) == "INVALID_REQUEST"
    assert stores.conversations.get_state("missing") is None
