"""First-insert and compare-and-swap races (plan F-03·F-04, contract 4.5 / 8.6), on memory and PostgreSQL.

Each race runs two calls in two threads (two pool connections on PostgreSQL) released by one barrier. The
first call runs inside a transaction that stays open for a moment, so the second call reads before the first
commits and must decide at its own write: a missing row cannot be locked, so only the insert's conflict
handling or the update's version condition can keep the outcome to one winner or one identical record.
"""
import threading
import time
from datetime import timedelta

import pytest
from indexer.contract.model_refs import TaskType
from indexer.contract.model_registry import TaskModelDefault
from indexer.contract.runs import RunStatus, StopReason
from indexer.store.errors import StoreError
from indexer.store.registration import register_document

from tests.support.contract_suite import implementations
from tests.support.store_data import ADMIN, TS, USER, answer, meta, run
from tests.support.stores import memory_stores, postgres_stores
from tests.test_store_registry import model, provider

stores = implementations(memory=memory_stores, postgres=postgres_stores)
HOLD = 0.3


def race(db, first, second):
    """Outcomes of `first` (held open for HOLD seconds before commit) and `second` started just after it."""
    barrier, outcomes = threading.Barrier(2), {}

    def attempt(name, call, hold):
        barrier.wait()
        try:
            if hold:
                with db.transaction():
                    value = call()
                    time.sleep(HOLD)
            else:
                time.sleep(HOLD / 3)
                value = call()
            outcomes[name] = ("ok", value)
        except StoreError as error:
            outcomes[name] = ("error", error.code)
        except Exception as error:  # noqa: BLE001 - a raw driver error (unique violation) is a failed race
            outcomes[name] = ("crash", type(error).__name__)

    threads = [threading.Thread(target=attempt, args=("first", first, True)),
               threading.Thread(target=attempt, args=("second", second, False))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes["first"], outcomes["second"]


def one_wins(outcomes, code):
    kinds = sorted(outcome[0] for outcome in outcomes)
    assert kinds == ["error", "ok"], outcomes
    assert next(outcome[1] for outcome in outcomes if outcome[0] == "error") == code


def test_f03_create_run_race_same_content_is_one_run(stores):
    first, second = race(stores.db, lambda: stores.runs.create_run(run()), lambda: stores.runs.create_run(run()))
    assert first == ("ok", run()) and second == ("ok", run())


def test_f03_create_run_race_other_content_conflicts(stores):
    other = run().model_copy(update={"snapshot_id": "s2"})
    outcomes = race(stores.db, lambda: stores.runs.create_run(run()), lambda: stores.runs.create_run(other))
    assert outcomes[0][0] == "ok" and outcomes[1] == ("error", "INVALID_REQUEST")
    assert stores.runs.get_run("r1").snapshot_id == "s1"


def test_f03_registration_race(stores):
    def register(document_meta):
        return lambda: register_document(stores.db, stores.documents, stores.security, document_meta)

    first, second = race(stores.db, register(meta("d1")), register(meta("d1")))
    assert first[0] == second[0] == "ok" and first[1] == second[1]
    outcomes = race(stores.db, register(meta("d2")), register(meta("d2", collection="other")))
    assert outcomes[0][0] == "ok" and outcomes[1] == ("error", "INVALID_REQUEST")
    assert stores.documents.get_document("d2").document.collection_id == "c1"
    assert stores.security.get_state("d2").state_version == 1


def test_f03_conversation_creation_race(stores):
    first, second = race(stores.db, lambda: stores.conversations.create_conversation("cv1", USER),
                         lambda: stores.conversations.create_conversation("cv1", USER))
    assert first[0] == second[0] == "ok"
    outcomes = race(stores.db, lambda: stores.conversations.create_conversation("cv2", USER),
                    lambda: stores.conversations.create_conversation("cv2", ADMIN))
    assert outcomes[0][0] == "ok" and outcomes[1] == ("error", "INVALID_REQUEST")
    assert stores.conversations.get_state("cv2").owner == USER


def task_default(model_id="m1") -> TaskModelDefault:
    return TaskModelDefault(task_type=TaskType.ANSWER_GENERATION, model_id=model_id, fallback_model_ids=[],
                            updated_by=ADMIN, updated_at=TS)


def registered_models(stores):
    stores.registry.put_provider(provider())
    stores.registry.put_model(model("m1"))
    stores.registry.put_model(model("m2"))


def test_f03_task_default_first_creation_race_has_one_winner(stores):
    registered_models(stores)
    outcomes = race(stores.db, lambda: stores.registry.put_task_defaults(task_default("m1"), None),
                    lambda: stores.registry.put_task_defaults(task_default("m2"), None))
    one_wins(outcomes, "STATE_VERSION_MISMATCH")
    winner = next(outcome[1] for outcome in outcomes if outcome[0] == "ok")
    assert stores.registry.get_task_defaults() == [winner]


def test_f03_task_default_replacement_race_has_one_winner(stores):
    registered_models(stores)
    saved = stores.registry.put_task_defaults(task_default("m1"), None)
    outcomes = race(stores.db, lambda: stores.registry.put_task_defaults(task_default("m2"), saved.updated_at),
                    lambda: stores.registry.put_task_defaults(task_default("m1"), saved.updated_at))
    one_wins(outcomes, "STATE_VERSION_MISMATCH")
    winner = next(outcome[1] for outcome in outcomes if outcome[0] == "ok")
    assert stores.registry.get_task_defaults() == [winner] and winner.updated_at > saved.updated_at


def test_f03_provider_and_model_first_registration_race(stores):
    first, second = race(stores.db, lambda: stores.registry.put_provider(provider()),
                         lambda: stores.registry.put_provider(provider(base_url="https://llm2.example/v1")))
    assert first[0] == second[0] == "ok"
    current = stores.registry.get_provider("p1")
    assert current.connection_version == 2 and current.base_url == "https://llm2.example/v1"
    assert stores.registry.get_provider("p1", connection_version=1).base_url == "https://llm.example/v1"
    first, second = race(stores.db, lambda: stores.registry.put_model(model("m1")),
                         lambda: stores.registry.put_model(model("m1")))
    assert first == second and first[1].model_version == 1


def test_f04_tool_result_race_keeps_one_result(stores):
    stores.runs.create_run(run())
    lease = stores.runs.acquire_lease("r1", "rt1", timedelta(minutes=1))
    result = {"tool_call_id": "t1", "tool": "search", "outcome": "empty", "performed": {}, "elapsed_ms": 3}
    outcomes = race(stores.db, lambda: stores.runs.save_tool_result("r1", result, lease.fencing_token),
                    lambda: stores.runs.save_tool_result("r1", result | {"elapsed_ms": 9}, lease.fencing_token))
    assert outcomes == (("ok", None), ("error", "INVALID_REQUEST"))
    assert stores.runs.get_tool_result("r1", "t1") == result


def test_8_6_completion_event_recovery_race_stores_one_event(stores):
    stores.runs.create_run(run())
    lease = stores.runs.acquire_lease("r1", "rt1", timedelta(minutes=1))
    stores.runs.finish_run("r1", RunStatus.COMPLETED, StopReason.GOALS_RESOLVED, answer(), 0, lease.fencing_token)
    first, second = race(stores.db, lambda: stores.runs.append_event("r1", "answer.completed", answer(), None, "a"),
                         lambda: stores.runs.append_event("r1", "answer.completed", answer(), None, "b"))
    assert first == second == ("ok", 1) and len(stores.runs.list_events("r1")) == 1


@pytest.mark.postgres
def test_f03_postgres_race_uses_two_connections(request):
    """The races above run on two pool connections: a held transaction is invisible to the other one."""
    pg = postgres_stores(request)
    seen = {}

    def read_other():
        seen["other"] = pg.runs.get_run("r1")

    with pg.db.transaction():
        pg.runs.create_run(run())
        reader = threading.Thread(target=read_other)
        reader.start()
        reader.join()
    assert seen["other"] is None and pg.runs.get_run("r1") == run()


def test_progress_event_appended_alone_does_not_deadlock_with_a_control_request(stores):
    """A control request locks the document row and appends its event at commit; a worker's progress event
    appended on its own meanwhile must wait for the row before it holds the event lock the request needs."""
    register_document(stores.db, stores.documents, stores.security, meta("d1"))

    def control():
        stores.documents.lock_for_change("d1")
        stores.documents.append_event("d1", "document.control", {"action": "pause"})

    first, second = race(stores.db, control,
                         lambda: stores.documents.append_event("d1", "document.extraction", {"done": 1}))
    assert first[0] == second[0] == "ok", (first, second)
    assert sorted(event.event for event in stores.documents.list_events("d1")) == [
        "document.control", "document.extraction"]
