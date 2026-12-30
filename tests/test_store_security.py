"""Contract 3.13 / 4.5 SecurityStore and the F-04 assessment lease, on memory and PostgreSQL."""
import threading
from datetime import timedelta

import pytest
from indexer.contract.ingestion import SecurityAssessmentSettings
from indexer.store.errors import StoreError
from indexer.store.registration import register_document
from indexer.store.security.interface import document_lease_key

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
    """The lease of the record's document version (3.13)."""
    key = ("d1", document_lease_key(recorded.target.source_sha256))
    return key, stores.security.assessment_leases.acquire(key, owner, TTL)


def record(stores, recorded, approval="not_required", *, token=None, expected=None):
    """Write `recorded` under `token`, or under a lease taken and released for this one write."""
    state = stores.security.get_state(recorded.document_id)
    key = None
    if token is None:
        key, lease = lease_for(stores, recorded)
        token = lease.fencing_token
    try:
        return stores.security.record_assessment(recorded, state.state_version if expected is None else expected,
                                                 derived(state, recorded, approval), token)
    finally:
        if key is not None:
            stores.security.assessment_leases.release(key, token)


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
    again = registered.security.record_assessment(recorded, 1, first, lease.fencing_token)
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


def test_4_5_an_assessment_is_written_only_with_the_token_of_its_lease(registered):
    recorded = assessment("a1")
    state = registered.security.get_state("d1")
    with pytest.raises(StoreError) as caught:
        registered.security.record_assessment(recorded, 1, derived(state, recorded, "pending"))
    assert caught.value.code == "INVALID_REQUEST"
    _, lease = lease_for(registered, recorded)
    with pytest.raises(StoreError) as caught:
        record(registered, recorded, token=lease.fencing_token + 1)
    assert caught.value.code == "STALE_WORKER"
    assert registered.security.get_state("d1").state_version == 1
    assert record(registered, recorded, token=lease.fencing_token).latest_assessment_id == "a1"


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


@pytest.mark.parametrize("change", ["version", "assessments", "same_decision", "deleted", "deleted_after_decision"])
def test_3_13_stale_decision_is_rejected(registered, change):
    pending = make_pending(registered)
    kwargs = {"expected": pending.state_version}
    if change == "version":
        kwargs["expected"] = pending.state_version - 1
    elif change == "assessments":
        kwargs["assessment_ids"] = ("a1", "other")
    elif change == "same_decision":
        registered.security.record_decision(decision("x0", expected=pending.state_version))
        kwargs["expected"] = pending.state_version + 1
    elif change == "deleted_after_decision":
        registered.security.record_decision(decision("x0", expected=pending.state_version))
        kwargs |= {"expected": pending.state_version + 1, "verdict": "rejected"}
        registered.documents.mark_deleted("d1", USER)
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


def test_3_13_a_decision_can_be_changed_either_way_and_each_is_kept(registered):
    state = make_pending(registered)
    for number, verdict in enumerate(["rejected", "approved", "rejected"]):
        state = registered.security.record_decision(
            decision(f"x{number}", expected=state.state_version, verdict=verdict))
        assert state.approval_state == verdict
    assert [item.decision for item in registered.security.list_decisions("d1")] == ["rejected", "approved", "rejected"]


@pytest.mark.parametrize("verdict", ["approved", "rejected"])
def test_3_13_nothing_is_assessed_after_a_decision(registered, verdict):
    pending = make_pending(registered)
    decided = registered.security.record_decision(decision(expected=pending.state_version, verdict=verdict))
    with pytest.raises(StoreError) as caught:
        record(registered, assessment("a2", classification="general", trigger="reprocess"))
    assert caught.value.code == "SECURITY_ALREADY_DECIDED"
    assert registered.security.get_state("d1") == decided and registered.security.get_assessment("a2") is None


def _while_holding(stores, first, second):
    """`second` in another thread while `first` holds its write open: it waits, then sees what `first` wrote."""
    failed = []

    def run():
        try:
            second()
        except StoreError as error:
            failed.append(error.code)

    thread = threading.Thread(target=run)
    with stores.db.transaction():
        first()
        thread.start()
        thread.join(0.3)
        assert thread.is_alive()
    thread.join(10)
    assert not thread.is_alive()
    return failed


def test_3_13_a_late_assessment_waits_for_the_decision_and_is_refused(registered):
    pending = make_pending(registered)
    late = assessment("a2", classification="general", trigger="reprocess")
    _, lease = lease_for(registered, late)
    failed = _while_holding(
        registered,
        lambda: registered.security.record_decision(decision(expected=pending.state_version)),
        lambda: registered.security.record_assessment(late, pending.state_version,
                                                      derived(pending, late, "not_required"), lease.fencing_token))
    assert failed == ["SECURITY_ALREADY_DECIDED"]
    assert registered.security.get_state("d1").approval_state == "approved"


def test_3_13_a_decision_waits_for_an_assessment_and_is_stale(registered):
    pending = make_pending(registered)
    failed = _while_holding(
        registered,
        lambda: record(registered, assessment("a2", classification="undetermined", unit="u2"), "pending"),
        lambda: registered.security.record_decision(decision(expected=pending.state_version)))
    assert failed == ["SECURITY_DECISION_STALE"] and registered.security.list_decisions("d1") == []


def test_3_13_of_two_competing_changes_of_a_decision_one_is_recorded(registered):
    pending = make_pending(registered)
    approved = registered.security.record_decision(decision(expected=pending.state_version))
    change = lambda name: registered.security.record_decision(
        decision(name, expected=approved.state_version, verdict="rejected"))
    assert _while_holding(registered, lambda: change("x2"), lambda: change("x3")) == ["SECURITY_DECISION_STALE"]
    assert [item.decision_id for item in registered.security.list_decisions("d1")] == ["x1", "x2"]


def test_3_13_a_change_of_a_decision_waits_for_the_deletion_and_is_stale(registered):
    pending = make_pending(registered)
    approved = registered.security.record_decision(decision(expected=pending.state_version))
    failed = _while_holding(
        registered,
        lambda: registered.documents.mark_deleted("d1", USER),
        lambda: registered.security.record_decision(
            decision("x2", expected=approved.state_version, verdict="rejected")))
    assert failed == ["SECURITY_DECISION_STALE"] and len(registered.security.list_decisions("d1")) == 1
