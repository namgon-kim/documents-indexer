"""#61 second review (R02-1, R06-1, R06-2, R07-1, R09-1): logical assessment targets apart from source elements,
assessment states and errors kept from the search to the executor, table context in every block, and the cost of
the assessment history."""
from tests.support.contract_suite import implementations
from tests.support.store_data import USER, assessment
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import para
from tests.test_security_service import FakeGateway, register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- R07-1 -------------------------------------------------------------------------------------------------------

def test_r07_1_valid_assessments_read_each_record_once(monkeypatch):
    from indexer.security import rules

    calls = []
    original = rules.item_keys
    monkeypatch.setattr(rules, "item_keys", lambda record: calls.append(record) or original(record))
    history = [assessment(f"a{index}", unit=f"u{index % 50}") for index in range(400)]
    valid = rules.valid_assessments(history)
    assert len(calls) == len(history)  # one pass, not every later record per record
    assert [record.assessment_id for record in valid] == [f"a{index}" for index in range(350, 400)]


def test_r07_1_a_record_reads_the_history_once(stores):
    """Recording reads the document's history once: `previous_assessment_id` comes from the same read."""
    from tests.test_assessment_review import CountingStore

    register(stores)
    service(stores, FakeGateway()).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)
    counting = CountingStore(stores.security)
    from indexer.security.service import SecurityService

    svc = SecurityService(counting, stores.documents, service(stores)._base, FakeGateway(), clock=stores.clock.now,
                          wait=lambda seconds: None)
    svc.assess("d1", [para("u1", 1, "바뀐 본문")], trigger="reprocess", requested_by=USER)
    assert counting.counts["list_assessments"] == 1
    [first, second] = stores.security.list_assessments("d1")
    assert second.previous_assessment_id == first.assessment_id


def test_r07_1_an_idempotent_retry_of_a_record_is_accepted(stores):
    """A record given again (a retried write) keeps the `previous_assessment_id` found when it was recorded."""
    from indexer.store.security.interface import item_key

    register(stores)
    first, second = (assessment(name, unit="u1").model_copy(update={"trigger": "query", "run_id": "r1"})
                     for name in ("a1", "a2"))
    svc = service(stores, FakeGateway())
    svc.record(first, initial_item_keys=[item_key(item) for item in first.target.items])
    svc.record(second)
    state = svc.record(second)
    assert [record.previous_assessment_id for record in stores.security.list_assessments("d1")] == [None, "a1"]
    assert state.latest_assessment_id == "a2"
