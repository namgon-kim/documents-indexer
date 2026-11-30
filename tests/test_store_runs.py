from indexer.store.runs.interface import build_turn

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
    assert code(stores.runs.create_run, run().model_copy(update={"snapshot_id": "s2"})) == "INVALID_REQUEST"


def test_8_1_create_retry_after_start_returns_the_run(stores):
    lease = started(stores)
    assert stores.runs.create_run(run()).lease == lease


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


def test_8_2_usage_is_recorded_under_the_lease(stores):
    from indexer.contract.runs import ExecutionLimits, ExecutionUsage

    lease = started(stores)
    zero = ExecutionLimits(**dict.fromkeys(ExecutionLimits.model_fields, 0))
    used = zero.model_copy(update={"max_tool_calls": 2, "max_model_calls": 1})
    usage = ExecutionUsage(used=used, reserved=zero)
    recorded = stores.runs.record_usage("r1", usage, [], lease.fencing_token)
    assert recorded.usage == usage and stores.runs.get_run("r1").usage == usage
    assert code(stores.runs.record_usage, "r1", usage, [], lease.fencing_token + 1) == "STALE_WORKER"
    complete(stores, lease)
    assert code(stores.runs.record_usage, "r1", usage, [], lease.fencing_token) == "RUN_ALREADY_FINISHED"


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


def test_8_6_post_finish_events_are_keyed_by_the_store_not_the_caller(stores):
    lease = started(stores)
    complete(stores, lease)
    ids = {stores.runs.append_event("r1", "answer.completed", answer(), dedupe_key=key)
           for key in (None, "k1", "k2", "answer.completed")}
    status = {"status": "completed", "state_version": 0}
    ids_status = {stores.runs.append_event("r1", "run.status", status, dedupe_key=key) for key in (None, "x", "y")}
    events = stores.runs.list_events("r1")
    assert len(ids) == 1 and len(ids_status) == 1 and len(events) == 2
    assert {event.dedupe_key for event in events} == {"final:answer.completed", "final:run.status"}


def test_8_6_live_events_cannot_take_the_reserved_final_key(stores):
    """R10: a caller key in the store's `final:` namespace would collide with post-finish recovery."""
    lease = started(stores)
    live = {"status": "running", "state_version": 0}
    assert code(stores.runs.append_event, "r1", "run.status", live, lease.fencing_token,
                "final:run.status") == "INVALID_REQUEST"
    assert stores.runs.append_event("r1", "run.status", live, lease.fencing_token, "run.status:1") == 1
    complete(stores, lease)
    status = {"status": "completed", "state_version": 0}
    recovered = stores.runs.append_event("r1", "run.status", status)
    assert recovered == 2 and stores.runs.append_event("r1", "run.status", status) == recovered
    assert [event.dedupe_key for event in stores.runs.list_events("r1")] == ["run.status:1", "final:run.status"]


@pytest.mark.parametrize("event, data", [
    ("run.status", {"status": "completed", "state_version": 0, "extra": "late"}),  # more than the final result
    ("run.status", {"status": "completed", "state_version": 7}),  # not the finalized ledger version
    ("run.status", {"status": "failed", "state_version": 0}),
    ("answer.completed", answer() | {"body": "rewritten"}),
    ("run.action", {"action_id": "late"}),  # a late work result
    ("run.coverage", {"requirement_id": "q1"}),
])
def test_8_6_finished_run_takes_only_its_finalized_result(stores, event, data):
    lease = started(stores)
    complete(stores, lease)
    assert code(stores.runs.append_event, "r1", event, data, None, "recovery") == "INVALID_REQUEST"
    assert stores.runs.list_events("r1") == []


def test_8_6_run_without_answer_has_no_completion_event(stores):
    lease = started(stores)
    stores.runs.finish_run("r1", RunStatus.FAILED, StopReason.INTERNAL_ERROR, None, 0, lease.fencing_token)
    assert code(stores.runs.append_event, "r1", "answer.completed", {}, None) == "INVALID_REQUEST"
    assert stores.runs.append_event("r1", "run.status", {"status": "failed", "state_version": 0}) == 1


def finished_ledger() -> dict:
    condition = {"condition_id": "c1", "kind": "period", "value": "2024", "origin": "user_explicit",
                 "confirmed": True}
    ref = {"document_id": "d1", "generation": 1, "element_id": "e1"}
    goal = {"goal_id": "g1", "conditions": [condition],
            "outputs": [{"key": "target", "values": [], "element_refs": [ref, ref], "entity_ids": ["n1"],
                         "evidence_ids": [], "document_ids": ["d1"]}]}
    sub = {"goal_id": "g2", "conditions": [condition], "outputs": [{"key": "x", "values": [], "element_refs": [],
                                                                     "entity_ids": ["n1", "n2"]}]}
    return ledger(version=1) | {"goals": [goal, sub]}


def turn_of(stores, run_id):
    """The caller builds the turn from the finished run's stored result (8.6)."""
    run = stores.runs.get_run(run_id)
    if run is None:
        return {"run_id": run_id}
    return build_turn(run, stores.runs.get_answer(run_id), stores.runs.get_ledger(run_id))


def test_7_8_turn_is_built_from_the_finished_run(stores):
    stores.conversations.create_conversation("cv1", USER)
    lease = started(stores, conversation_id="cv1")
    assert code(stores.conversations.append_turn, "cv1", {"run_id": "r1"}) == "INVALID_REQUEST"  # run not finished
    stores.runs.save_ledger("r1", finished_ledger(), 0, lease.fencing_token)
    citation = {"citation_id": "ct1", "number": 1, "evidence_ref": {}, "display": {}, "region_image_available": False}
    clarification = {"goal_id": "g1", "question": "which year?", "candidates": []}
    stored = answer() | {"citations": [citation], "clarifications": [clarification], "answer_status": "ambiguous"}
    stores.runs.finish_run("r1", RunStatus.COMPLETED, StopReason.GOALS_RESOLVED, stored, 1, lease.fencing_token)
    assert code(stores.conversations.append_turn, "cv1", turn_of(stores, "r1"), lease.fencing_token + 1) == "STALE_WORKER"
    altered = turn_of(stores, "r1") | {"question": "changed"}
    assert code(stores.conversations.append_turn, "cv1", altered, lease.fencing_token) == "INVALID_REQUEST"
    stores.conversations.append_turn("cv1", turn_of(stores, "r1"), lease.fencing_token)
    state = stores.conversations.append_turn("cv1", turn_of(stores, "r1"))  # recovery retry adds nothing
    goal = finished_ledger()["goals"][0]
    assert state.owner == USER and state.turns == [{
        "run_id": "r1", "question": "q", "answer_status": "ambiguous",
        "focus": {"entity_ids": ["n1", "n2"], "element_refs": goal["outputs"][0]["element_refs"][:1],
                  "conditions": goal["conditions"]},
        "clarifications": [clarification], "citations": ["ct1"]}]
    stores.conversations.create_conversation("cv2", USER)
    assert code(stores.conversations.append_turn, "cv2", turn_of(stores, "r1")) == "INVALID_REQUEST"  # another conversation's run
    assert code(stores.conversations.append_turn, "cv1", turn_of(stores, "missing")) == "RUN_NOT_FOUND"
    assert stores.conversations.get_state("cv2").turns == []
    assert stores.conversations.get_state("missing") is None


def test_7_8_run_without_answer_gets_a_turn_with_null_status(stores):
    stores.conversations.create_conversation("cv1", USER)
    lease = started(stores, conversation_id="cv1")
    stores.runs.finish_run("r1", RunStatus.CANCELLED, StopReason.CANCELLED, None, 0, lease.fencing_token)
    turn = stores.conversations.append_turn("cv1", turn_of(stores, "r1")).turns[0]
    assert turn["answer_status"] is None and turn["citations"] == [] and turn["question"] == "q"
