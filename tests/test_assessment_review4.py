"""#61 fourth review (N02-1, N03, N04, R09-4): the meaning of a result kept through merging, every value assessed as
it is provided, the call's lease guarding every record of its results, and the same guarantees on every split."""
from datetime import timedelta

from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import MarkerGateway, para
from tests.test_security_service import register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- N04 ---------------------------------------------------------------------------------------------------------

def test_n04_records_of_a_call_whose_lease_was_reclaimed_are_rejected(stores):
    """The call's lease expires and another worker takes the target while the model runs: none of the call's
    records — one per classification of its items — is written, whatever its own target."""
    from indexer.store.security.interface import assessment_target_key

    register(stores)
    items = [para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")]
    key = ("d1", assessment_target_key("d1", service(stores)._target(None, items)))

    class Reclaimed(MarkerGateway):
        def __call__(self, request):
            stores.clock.advance(minutes=6)
            assert stores.security.assessment_leases.acquire(key, "new-worker", timedelta(minutes=5)) is not None
            return super().__call__(request)

    outcome = service(stores, Reclaimed()).assess("d1", items, trigger="upload", requested_by=USER)
    assert outcome.statuses == ("unavailable", "unavailable")
    assert stores.security.list_assessments("d1") == []


def test_n04_a_live_lease_records_every_classification_of_its_call(stores):
    register(stores)
    items = [para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")]
    service(stores, MarkerGateway()).assess("d1", items, trigger="upload", requested_by=USER)
    assert sorted(record.classification for record in stores.security.list_assessments("d1")) == [
        "general", "sensitive"]
