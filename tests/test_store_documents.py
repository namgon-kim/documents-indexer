"""Contract 4.5 DocumentStore and plan F-03 registration, on memory and PostgreSQL."""
import pytest
from indexer.contract.common import Actor
from indexer.store.documents.interface import DocumentMeta
from indexer.store.errors import StoreError
from indexer.store.registration import register_document
from pydantic import ValidationError

from tests.support.contract_suite import implementations
from tests.support.faults import FaultPlan, InjectedFault
from tests.support.store_data import USER, meta
from tests.support.stores import memory_stores, postgres_stores

stores = implementations(memory=memory_stores, postgres=postgres_stores)


def register(stores, document_meta, **kwargs):
    return register_document(stores.db, stores.documents, stores.security, document_meta, **kwargs)


def test_2_4_registration_creates_meta_and_not_evaluated_state(stores):
    state = register(stores, meta("d1", tags=(" a ", "a", "b")))
    record = stores.documents.get_document("d1")
    assert state.approval_state == "not_evaluated" and state.classification is None and state.state_version == 1
    assert record.document.security == state and record.deleted_at is None
    assert record.document.tags == ["a", "b"] and record.document.access_tags == ["team"]
    assert record.document.owner == USER and record.document.parent is None
    assert "parent" not in record.document.to_contract()


def test_2_4_owner_is_required(stores):
    with pytest.raises(ValidationError):
        DocumentMeta.model_validate({**meta("d1").model_dump(), "owner": None})
    with pytest.raises(ValidationError):
        meta("d1", owner=Actor(actor_type="system", system_component="indexer"))
    unvalidated = meta("d1").model_copy(update={"owner": None})
    with pytest.raises(StoreError) as caught:
        register(stores, unvalidated)
    assert caught.value.code == "INVALID_REQUEST"
    assert stores.documents.get_document("d1") is None


def test_f03_registration_retry_is_idempotent_and_conflicting_content_is_rejected(stores):
    first = register(stores, meta("d1"))
    assert register(stores, meta("d1")) == first
    with pytest.raises(StoreError) as caught:
        register(stores, meta("d1", collection="other"))
    assert caught.value.code == "INVALID_REQUEST"


def test_f03_registration_rollback_leaves_no_partial_meta(stores):
    with pytest.raises(InjectedFault):
        register(stores, meta("d1"), faults=FaultPlan().fail("register_document.after_meta"))
    assert stores.documents.get_document("d1") is None
    assert stores.security.get_state("d1") is None
    register(stores, meta("d1"))  # the retry registers normally
    assert stores.security.get_state("d1").approval_state == "not_evaluated"


def test_2_4_child_document_keeps_parent(stores):
    register(stores, meta("p1"))
    register(stores, meta("c1", parent="p1"))
    assert stores.documents.get_document("c1").document.parent.document_id == "p1"
    with pytest.raises(StoreError) as caught:
        register(stores, meta("c2", parent="missing"))
    assert caught.value.code == "DOCUMENT_NOT_FOUND"


def test_4_5_set_tags_normalizes_and_rejects_invalid(stores):
    register(stores, meta("d1"))
    record = stores.documents.set_tags("d1", ["x", "가", "x"], USER)
    assert record.document.tags == ["x", "가"] and record.meta_version == 2
    record = stores.documents.set_access_tags("d1", ["t2"], USER)
    assert record.document.access_tags == ["t2"] and record.document.tags == ["x", "가"]
    with pytest.raises(StoreError):
        stores.documents.set_tags("d1", ["x" * 65], USER)


def test_2_4_source_reading_is_stored_with_the_document_and_replaced_or_cleared(stores):
    from indexer.contract.documents import SourceReading
    register(stores, meta("d1", source_reading=SourceReading(text_encoding="cp949", delimiter=";")))
    assert stores.documents.get_document("d1").document.source_reading == SourceReading(text_encoding="cp949",
                                                                                         delimiter=";")
    stores.documents.set_source_reading("d1", SourceReading(header="first_row"))
    record = stores.documents.get_document("d1")
    assert record.document.source_reading == SourceReading(header="first_row") and record.meta_version == 2
    stores.documents.set_source_reading("d1", None)
    assert stores.documents.get_document("d1").document.source_reading is None
    register(stores, meta("d2"))
    assert stores.documents.get_document("d2").document.source_reading is None


def test_2_4_the_language_of_the_published_generation_is_set_and_cleared(stores):
    register(stores, meta("d1"))
    assert stores.documents.set_language("d1", "ko").document.language == "ko"
    assert stores.documents.set_language("d1", None).document.language is None
    assert stores.documents.get_document("d1").document.language is None


def test_4_5_deleted_document_rejects_meta_writes(stores):
    register(stores, meta("d1"))
    stores.clock.advance(minutes=1)
    deleted = stores.documents.mark_deleted("d1", USER)
    assert deleted.deleted_at == stores.clock.now()
    assert stores.documents.mark_deleted("d1", USER).deleted_at == deleted.deleted_at  # idempotent
    with pytest.raises(StoreError) as caught:
        stores.documents.set_tags("d1", ["b"], USER)
    assert caught.value.code == "DOCUMENT_NOT_FOUND"


def in_c1(document):
    return document.collection_id == "c1"


def test_4_5_list_applies_the_access_predicate_and_pages(stores):
    for index in range(5):
        register(stores, meta(f"d{index}", collection="c1" if index % 2 == 0 else "c2"))
    stores.documents.mark_deleted("d4", USER)
    conditions = {"access": "fingerprint-u1", "collection_ids": ["c1"]}
    page = stores.documents.list_documents(in_c1, limit=1, conditions=conditions)
    assert [document.document_id for document in page.items] == ["d0"] and page.continuation.has_more
    page = stores.documents.list_documents(in_c1, cursor=page.continuation.next_cursor, limit=1,
                                           conditions=dict(conditions))
    assert [document.document_id for document in page.items] == ["d2"]
    assert page.continuation.has_more is False and page.total_count is None
    with pytest.raises(StoreError) as caught:
        stores.documents.list_documents(lambda document: True, cursor="not-a-cursor", conditions=conditions)
    assert caught.value.code == "CURSOR_INVALID"


@pytest.mark.parametrize("other", [
    {"access": "fingerprint-u1", "collection_ids": ["c2"]},  # other filter
    {"access": "fingerprint-u2", "collection_ids": ["c1"]},  # other requester
    {"access": "fingerprint-u1", "collection_ids": ["c1"], "snapshot_id": "s2"},  # other snapshot
])
def test_1_9_cursor_is_bound_to_its_conditions(stores, other):
    for index in range(3):
        register(stores, meta(f"d{index}"))
    conditions = {"access": "fingerprint-u1", "collection_ids": ["c1"]}
    cursor = stores.documents.list_documents(in_c1, limit=1, conditions=conditions).continuation.next_cursor
    with pytest.raises(StoreError) as caught:
        stores.documents.list_documents(in_c1, cursor=cursor, limit=1, conditions=other)
    assert caught.value.code == "CURSOR_INVALID" and caught.value.error.category == "invalid_request"


def test_1_9_cursor_of_one_list_is_not_valid_for_another(stores):
    for index in range(3):
        register(stores, meta(f"d{index}"))
    conditions = {"access": "fingerprint-u1"}
    cursor = stores.documents.list_documents(in_c1, limit=1, conditions=conditions).continuation.next_cursor
    with pytest.raises(StoreError) as caught:
        stores.security.list_pending(in_c1, cursor, conditions=conditions)
    assert caught.value.code == "CURSOR_INVALID"
