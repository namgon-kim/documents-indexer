"""Contract 3.13 / 4.5 SecurityStore and the F-04 assessment lease, on memory and PostgreSQL."""
from datetime import timedelta

import pytest
from indexer.contract.ingestion import SecurityAssessmentSettings
from indexer.store.errors import StoreError
from indexer.store.registration import register_document
from indexer.store.security.interface import item_lease_key

from tests.support.contract_suite import implementations
from tests.support.store_data import ADMIN, USER, assessment, decision, derived, meta
from tests.support.stores import memory_stores, postgres_stores

stores = implementations(memory=memory_stores, postgres=postgres_stores)
TTL = timedelta(minutes=5)


@pytest.fixture
def registered(stores):
    register_document(stores.db, stores.documents, stores.security, meta("d1"))
    return stores


def lease_for(stores, recorded, owner="w1"):
    """The lease of the record's one item (#61 review N06: a lease per item)."""
    key = ("d1", item_lease_key(recorded.target.items[0]))
    return key, stores.security.assessment_leases.acquire(key, owner, TTL)


def record(stores, recorded, approval="not_required", *, token=None, expected=None):
    state = stores.security.get_state(recorded.document_id)
    if token is None and recorded.trigger in {"upload", "reprocess"}:
        token = lease_for(stores, recorded)[1].fencing_token
    return stores.security.record_assessment(recorded, state.state_version if expected is None else expected,
                                             derived(state, recorded, approval), None if token is None else [token])


def make_pending(stores):
    return record(stores, assessment("a1", classification="undetermined"), "pending")


def test_3_13_record_assessment_appends_record_and_advances_state(registered):
    state = record(registered, assessment("a1"))
    assert state.state_version == 2 and state.latest_assessment_id == "a1"
    assert state.approval_state == "not_required" and state.updated_at == registered.clock.now()
    assert registered.security.get_state("d1") == state
    assert [item.assessment_id for item in registered.security.list_assessments("d1")] == ["a1"]
    assert registered.documents.get_document("d1").document.security == state


def test_3_13_duplicate_assessment_is_idempotent(registered):
    recorded = assessment("a1")
    _, lease = lease_for(registered, recorded)
    first = record(registered, recorded, token=lease.fencing_token)
    again = registered.security.record_assessment(recorded, 1, first, [lease.fencing_token])
    assert again == first and len(registered.security.list_assessments("d1")) == 1
    with pytest.raises(StoreError):  # same id, different content
        record(registered, assessment("a1", classification="sensitive"), token=lease.fencing_token)


def test_3_13_state_version_compare_and_swap(registered):
    record(registered, assessment("a1"))
    with pytest.raises(StoreError) as caught:
        record(registered, assessment("a2", unit="u2"), expected=1)
    assert caught.value.code == "STATE_VERSION_MISMATCH"
    assert registered.security.get_assessment("a2") is None


def test_f04_expired_assessment_lease_rejects_late_write(registered):
    recorded = assessment("a1")
    key, lease = lease_for(registered, recorded)
    assert lease_for(registered, recorded, owner="w2")[1] is None  # the same range is shared, not re-run
    registered.clock.advance(minutes=6)
    late = registered.security.assessment_leases.acquire(key, "w2", TTL)
    assert late.fencing_token == lease.fencing_token + 1
    with pytest.raises(StoreError) as caught:
        record(registered, recorded, token=lease.fencing_token)
    assert caught.value.code == "STALE_WORKER"
    assert registered.security.get_state("d1").state_version == 1
    record(registered, recorded, token=late.fencing_token)


def test_4_5_worker_assessment_needs_token_and_unleased_query_assessment_does_not(registered):
    with pytest.raises(StoreError) as caught:
        state = registered.security.get_state("d1")
        registered.security.record_assessment(assessment("a1"), 1, derived(state, assessment("a1"), "pending"))
    assert caught.value.code == "INVALID_REQUEST"
    state = record(registered, assessment("q1", trigger="query"))  # no lease was taken for this target
    assert state.latest_assessment_id == "q1"


@pytest.mark.parametrize("trigger", ["query", "direct_read"])
def test_4_5_leased_query_time_assessment_cannot_skip_the_token(registered, trigger):
    recorded = assessment("q1", trigger=trigger)
    _, lease = lease_for(registered, recorded)
    with pytest.raises(StoreError) as caught:
        record(registered, recorded)  # token omitted although the target is leased
    assert caught.value.code == "STALE_WORKER"
    with pytest.raises(StoreError) as caught:
        record(registered, recorded, token=lease.fencing_token + 1)
    assert caught.value.code == "STALE_WORKER"
    assert registered.security.get_state("d1").state_version == 1
    assert record(registered, recorded, token=lease.fencing_token).latest_assessment_id == "q1"


def test_f04_expired_query_time_assessor_late_write_is_rejected(registered):
    recorded = assessment("q1", trigger="query")
    key, lease = lease_for(registered, recorded)
    registered.clock.advance(minutes=6)
    late = registered.security.assessment_leases.acquire(key, "w2", TTL)
    for token in (lease.fencing_token, None):
        with pytest.raises(StoreError) as caught:
            record(registered, recorded, token=token)
        assert caught.value.code == "STALE_WORKER"
    assert registered.security.get_assessment("q1") is None
    assert registered.security.get_state("d1").state_version == 1
    record(registered, recorded, token=late.fencing_token)


def test_4_5_deleted_document_rejects_assessment(registered):
    recorded = assessment("a1")
    _, lease = lease_for(registered, recorded)
    registered.documents.mark_deleted("d1", USER)
    with pytest.raises(StoreError) as caught:
        record(registered, recorded, token=lease.fencing_token)
    assert caught.value.code == "DOCUMENT_NOT_FOUND"


def test_3_13_decision_on_pending_state(registered):
    pending = make_pending(registered)
    state = registered.security.record_decision(decision(expected=pending.state_version))
    assert state.approval_state == "approved" and state.state_version == pending.state_version + 1
    assert registered.security.record_decision(decision(expected=pending.state_version)) == state  # idempotent


@pytest.mark.parametrize("change", ["version", "assessments", "not_pending", "deleted"])
def test_3_13_stale_decision_is_rejected(registered, change):
    pending = make_pending(registered)
    kwargs = {"expected": pending.state_version}
    if change == "version":
        kwargs["expected"] = pending.state_version - 1
    elif change == "assessments":
        kwargs["assessment_ids"] = ("a1", "other")
    elif change == "not_pending":
        registered.security.record_decision(decision("x0", expected=pending.state_version, verdict="rejected"))
        kwargs["expected"] = pending.state_version + 1
    else:
        registered.documents.mark_deleted("d1", USER)
    with pytest.raises(StoreError) as caught:
        registered.security.record_decision(decision(**kwargs))
    assert caught.value.code == "SECURITY_DECISION_STALE"


def test_3_13_decision_with_outdated_state_after_new_assessment_is_rejected(registered):
    pending = make_pending(registered)
    record(registered, assessment("a2", classification="undetermined", unit="u2"), "pending")
    with pytest.raises(StoreError) as caught:
        registered.security.record_decision(decision(expected=pending.state_version))
    assert caught.value.code == "SECURITY_DECISION_STALE"


def test_3_13_item_states_need_same_range_kind_and_hash(registered):
    from indexer.store.security.interface import item_key

    record(registered, assessment("a1"))
    key = item_key(assessment("a1").target.items[0])
    assert registered.security.item_states("d1", [
        key, (key[0], key[1], "sha256:" + "2" * 64), (key[0], "ocr", key[2])]) == ["assessed", "none", "none"]
    assert registered.security.item_states("d1", []) == []


def test_3_13_parts_of_one_element_are_separate_targets(registered):
    """#61 review R02: the same range with another part (a table's row block) is another target."""
    from indexer.contract.values import AssessmentSubject, ElementRange, RowRange
    from indexer.store.security.interface import identity_key, item_key

    record(registered, assessment("a1"))
    item = assessment("a1").target.items[0]
    part = item.model_copy(update={"subject": AssessmentSubject(kind="element", element_id="e1", element_range=(
        ElementRange(kind="row_range", row_range=RowRange(start_row=0, end_row=9))))})
    assert identity_key(part) != identity_key(item)
    assert registered.security.item_states("d1", [item_key(part)]) == ["none"]


def test_3_13_range_key_ignores_fields_without_a_value(registered):
    """#61 C1: a location built with explicit `None` values and one that omits them are the same range."""
    from indexer.contract.source_units import SourceUnitKind
    from indexer.contract.values import SourceLocation, SourceRange
    from indexer.store.security.interface import source_range_key

    explicit = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind=SourceUnitKind.PAGE, page_number=1,
                              sheet_name=None, a1_range=None, slide_number=None, paragraph_path=None)
    omitted = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind=SourceUnitKind.PAGE, page_number=1)
    assert source_range_key(SourceRange(document_id="d1", source_unit_ids=["u1"], source_locations=[explicit])) \
        == source_range_key(SourceRange(document_id="d1", source_unit_ids=["u1"], source_locations=[omitted]))


def test_3_13_failed_or_undetermined_counts_as_assessed_only_after_approval(registered):
    from indexer.store.security.interface import item_key

    pending = make_pending(registered)
    key = [item_key(assessment("a1").target.items[0])]
    assert registered.security.item_states("d1", key) == ["recorded"]
    registered.security.record_decision(decision(expected=pending.state_version))
    assert registered.security.item_states("d1", key) == ["assessed"]


def test_3_13_list_pending_applies_access_predicate(registered):
    register_document(registered.db, registered.documents, registered.security, meta("d2"))
    make_pending(registered)
    page = registered.security.list_pending(lambda document: True, conditions={"access": "admin"})
    assert [document.document_id for document in page.items] == ["d1"]
    assert registered.security.list_pending(lambda document: False, conditions={"access": "user"}).items == []


def test_3_13_settings_version_changes_on_every_save(registered):
    assert registered.security.get_settings() is None
    settings = SecurityAssessmentSettings(base_instructions_version="b1", additional_instructions="no salaries",
                                          additional_instructions_version=None, updated_by=ADMIN,
                                          updated_at=registered.clock.now())
    first = registered.security.put_settings(settings)
    second = registered.security.put_settings(settings)
    assert first.additional_instructions_version != second.additional_instructions_version
    assert registered.security.get_settings() == second
    cleared = registered.security.put_settings(settings.model_copy(update={"additional_instructions": None}))
    assert cleared.additional_instructions_version is None
