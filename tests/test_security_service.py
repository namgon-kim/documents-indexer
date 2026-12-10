"""Group 1 I-01·I-02 and plan F-10: the `security` service on memory and PostgreSQL stores.

Covers appendix A cases 1–5 and 7 at service level (no real model calls: the assessor is a fake gateway).
"""
from datetime import timedelta

import pytest
from indexer.access import DocumentFacts, can_access
from indexer.contract.common import Actor, RequestContext
from indexer.contract.errors import make_error
from indexer.contract.values import SourceLocation, SourceRange
from indexer.security import (
    AssessorReply,
    BaseInstructions,
    SecurityService,
    SecurityServiceError,
    assessment_value,
    make_item,
)
from indexer.store.errors import StoreError
from indexer.store.registration import register_document
from indexer.store.security.interface import item_lease_key

from tests.support.contract_suite import implementations
from tests.support.store_data import ADMIN, USER, meta
from tests.support.stores import memory_stores, postgres_stores

stores = implementations(memory=memory_stores, postgres=postgres_stores)
BASE = BaseInstructions(version="base-1", text="(base instructions)")
OTHER_USER = Actor(actor_type="user", user_id="u2", role="user")
DENIED = {"external_transfer": "denied", "policy_version": "p2"}


def context(actor, policy=None):
    return RequestContext.model_validate({
        "actor": actor.to_contract(), "access_scope": {"collection_ids": ["c1"], "scope_version": "s1"},
        "data_policy": policy or {"external_transfer": "allowed", "policy_version": "p1"}})


def item(unit="u1", text="본문", *, stored=True, document_id="d1"):
    location = SourceLocation(document_id=document_id, source_unit_id=unit, unit_kind="page", page_number=1)
    source_range = SourceRange(document_id=document_id, source_unit_ids=[unit], source_locations=[location])
    return make_item(source_range, "body_text", assessment_value("body_text", text=text), stored=stored)


class FakeGateway:
    """Stands in for the F-06 gateway: replies are taken in order; `before` runs inside a call."""

    def __init__(self, *replies, before=None):
        self.replies, self.calls, self.before = list(replies), [], before

    def __call__(self, request):
        self.calls.append(request)
        if self.before:
            self.before(request)
        reply = self.replies.pop(0) if self.replies else "general"
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, AssessorReply):
            return reply
        return AssessorReply(status="output", output={
            "classification": reply, "confidence": 0.8, "findings": [],
            "items": [{"index": index, "classification": reply} for index in range(len(request.items))]})


def service(stores, gateway=None, **options):
    return SecurityService(stores.security, stores.documents, BASE, gateway, clock=stores.clock.now,
                           wait=options.pop("wait", lambda seconds: None), **options)


def set_mode(stores, mode):
    """The assessment mode in force (#51); `content` goes to the store directly (`use_mode`)."""
    from tests.support.ingestion import use_mode

    use_mode(stores, mode)


def register(stores, document_id="d1", *, owner=USER, policy=None, mode="content"):
    """A document registered under an assessment mode: the element-level (`content`, #61) one unless told."""
    set_mode(stores, mode)
    document = meta(document_id, owner=owner)
    if policy:
        document = type(document).model_validate(document.model_dump() | {"data_policy": policy})
    register_document(stores.db, stores.documents, stores.security, document)


def upload(svc, *items):
    return svc.assess("d1", list(items), trigger="upload", requested_by=USER)


@pytest.fixture
def user_doc(stores):
    register(stores)
    return stores


def published(stores, classification="general", owner=USER):
    """A document whose first assessment settled with one unit."""
    register(stores, owner=owner)
    upload(service(stores, FakeGateway(classification)), item("u1"))
    return stores


# --- I-01 first assessment ------------------------------------------------------------------------------


def test_i01_first_assessment_stays_not_evaluated_until_every_unit_settles(user_doc):
    seen = []
    gateway = FakeGateway("general", "general", AssessorReply(
        status="failed", error=make_error("DEADLINE_EXCEEDED", "timeout")),
        before=lambda request: seen.append(user_doc.security.get_state("d1").approval_state))
    outcome = upload(service(user_doc, gateway), item("u1"), item("u2"), item("u3"))
    assert seen == ["not_evaluated", "not_evaluated", "not_evaluated"]
    state = user_doc.security.get_state("d1")
    assert state.approval_state == "pending" and state.classification == "undetermined"
    assert len(outcome.recorded) == 3 and outcome.statuses == ("assessed",) * 3
    failed = user_doc.security.get_assessment(outcome.recorded[2])
    assert failed.execution_status == "failed" and failed.classification is None
    assert state.approval_basis_assessment_ids == [failed.assessment_id]


def test_i01_upload_by_approver_and_by_user(stores):
    register(stores, "d1", owner=ADMIN)
    svc = service(stores, FakeGateway("sensitive"))
    svc.assess("d1", [item("u1")], trigger="upload", requested_by=ADMIN)
    assert stores.security.get_state("d1").approval_state == "not_required"
    register(stores, "d2", owner=USER)
    svc = service(stores, FakeGateway("sensitive"))
    svc.assess("d2", [item("u1", document_id="d2")], trigger="upload", requested_by=USER)
    assert stores.security.get_state("d2").approval_state == "pending"  # appendix A case 1


def test_i01_resumed_first_assessment_does_not_rerun_recorded_units(user_doc):
    crashing = FakeGateway("general", RuntimeError("worker crashed"))
    with pytest.raises(RuntimeError):
        upload(service(user_doc, crashing), item("u1"), item("u2"))
    assert user_doc.security.get_state("d1").approval_state == "not_evaluated"
    gateway = FakeGateway("general")
    upload(service(user_doc, gateway), item("u1"), item("u2"))
    assert [request.items[0].source_range.source_unit_ids for request in gateway.calls] == [["u2"]]
    assert user_doc.security.get_state("d1").approval_state == "not_required"


def test_i01_output_outside_the_format_is_a_failed_assessment(user_doc):
    gateway = FakeGateway(AssessorReply(status="output", output={"classification": "secret", "findings": []}))
    outcome = upload(service(user_doc, gateway), item("u1"))
    recorded = user_doc.security.get_assessment(outcome.recorded[0])
    assert recorded.execution_status == "failed" and recorded.error.code == "SECURITY_OUTPUT_INVALID"
    assert user_doc.security.get_state("d1").approval_state == "pending"


def test_i01_findings_point_at_item_locations_without_excerpts(user_doc):
    output = {"classification": "sensitive", "confidence": 0.7,
              "findings": [{"category": "personal", "reason": "주민번호 형식", "item_indexes": [0]}]}
    outcome = upload(service(user_doc, FakeGateway(AssessorReply(status="output", output=output))), item("u1"))
    finding = user_doc.security.get_assessment(outcome.recorded[0]).findings[0]
    assert finding.source_locations[0].source_unit_id == "u1" and finding.provenance.origin == "model_generated"
    assert "본문" not in str(user_doc.security.get_assessment(outcome.recorded[0]).to_contract())


def test_i01_document_policy_denied_without_local_model_fails_and_waits(stores):
    register(stores, policy=DENIED)
    outcome = upload(service(stores, FakeGateway(AssessorReply(status="no_model"))), item("u1"))
    recorded = stores.security.get_assessment(outcome.recorded[0])
    assert recorded.execution_status == "failed" and recorded.error.code == "EXTERNAL_PROCESSING_DISABLED"
    assert stores.security.get_state("d1").approval_state == "pending"


# --- F-10 / I-04 pre-provision check ----------------------------------------------------------------------


def test_f10_assessed_content_is_reused_without_a_model_call(stores):
    published(stores)
    gateway = FakeGateway()
    check = service(stores, gateway).ensure_assessed("d1", [item("u1")], "direct_read", context(USER), generation=1)
    assert check.statuses == ("provisionable",) and gateway.calls == []


def test_f10_changed_content_at_the_same_range_is_assessed_again(stores):
    """Appendix A case 4."""
    published(stores)
    gateway = FakeGateway("general")
    changed = item("u1", "바뀐 본문")
    check = service(stores, gateway).ensure_assessed("d1", [changed], "query", context(USER), generation=1,
                                                     run_id="r1")
    assert len(gateway.calls) == 1 and check.statuses == ("provisionable",)
    latest = stores.security.list_assessments("d1")[-1]
    assert latest.trigger == "query" and latest.run_id == "r1" and latest.target.generation == 1
    assert latest.previous_assessment_id == stores.security.list_assessments("d1")[0].assessment_id


def test_f10_sensitive_query_result_withholds_only_that_content_and_keeps_the_approval(stores):
    """#61: a query-time result never changes the document's approval; content it does not pass is withheld."""
    published(stores)
    before = stores.security.get_state("d1")
    check = service(stores, FakeGateway("sensitive")).ensure_assessed(
        "d1", [item("u2", "새 내용"), item("u1")], "query", context(USER), generation=1, run_id="r1")
    assert check.statuses == ("withheld", "provisionable")  # no reason is returned (4.9 비노출)
    assert stores.security.get_state("d1") == before and len(stores.security.list_assessments("d1")) == 1
    assert can_access(context(USER), None, DocumentFacts(stores.documents.get_document("d1").document))


def test_f10_request_only_restriction_is_incomplete_and_not_recorded(stores):
    published(stores)
    before = stores.security.get_state("d1")
    reply = AssessorReply(status="no_model", request_only=True, error=make_error(
        "EXTERNAL_PROCESSING_DISABLED", "policy", details={"rule": 4, "causes": "EXTERNAL_PROCESSING_DISABLED"}))
    check = service(stores, FakeGateway(reply)).ensure_assessed(
        "d1", [item("u2", "새 내용")], "query", context(USER, DENIED), generation=1, run_id="r1")
    assert check.statuses == ("incomplete",)
    assert stores.security.get_state("d1") == before and len(stores.security.list_assessments("d1")) == 1


@pytest.mark.parametrize("code, causes", [
    ("MODEL_UNAVAILABLE", "NO_TASK_DEFAULT"),  # no registered default
    ("MODEL_UNAVAILABLE", "MODEL_NOT_FOUND"),  # the default refers to an unregistered model
    ("MODEL_UNAVAILABLE", "MODEL_UNAVAILABLE"),  # every candidate disabled
    ("MODEL_UNAVAILABLE", "MODEL_TYPE_MISMATCH"),  # missing capability
    ("EXTERNAL_PROCESSING_DISABLED", "EXTERNAL_PROCESSING_DISABLED,MODEL_UNAVAILABLE"),  # not request-only
])
def test_f10_query_time_call_without_a_result_is_failed_and_not_recorded(stores, code, causes):
    """#61 C9: no model (any cause) at query time is not a result of the document: nothing is recorded, the
    approval stays and the check is incomplete. At upload the same reply is a recorded failure (R13)."""
    published(stores)
    before = stores.security.get_state("d1")
    error = make_error(code, "no model", category="policy_denied" if code.startswith("EXTERNAL") else "unsupported",
                       details={"rule": 4, "causes": causes})
    check = service(stores, FakeGateway(AssessorReply(status="no_model", error=error))).ensure_assessed(
        "d1", [item("u2", "새 내용")], "query", context(USER, DENIED), generation=1, run_id="r1")
    assert check.statuses == ("failed",)  # no model: the call gave no result (#61 review R06)
    assert stores.security.get_state("d1") == before and len(stores.security.list_assessments("d1")) == 1


def test_f10_query_time_call_past_the_deadline_is_a_timeout_and_not_recorded(stores):
    published(stores)
    before = stores.security.get_state("d1")
    reply = AssessorReply(status="failed", error=make_error("DEADLINE_EXCEEDED", "timeout"))
    check = service(stores, FakeGateway(reply)).ensure_assessed(
        "d1", [item("u2", "새 내용")], "query", context(USER), generation=1, run_id="r1")
    assert check.statuses == ("timeout",)
    assert stores.security.get_state("d1") == before and len(stores.security.list_assessments("d1")) == 1


def test_f10_upload_without_a_model_is_a_recorded_failure(user_doc):
    upload(service(user_doc, FakeGateway(AssessorReply(status="no_model", request_only=True))), item("u1"))
    assert user_doc.security.list_assessments("d1")[-1].execution_status == "failed"
    assert user_doc.security.get_state("d1").approval_state == "pending"


def test_f10_items_of_a_unit_are_assessed_in_batches_of_bounded_size(user_doc):
    """#61: a unit's items are cut into batches of `ASSESS_BATCH_CHARS`, the same batches for the same items."""
    from indexer.security.service import ASSESS_BATCH_CHARS, assessment_batches

    long_text = "가" * (ASSESS_BATCH_CHARS // 2 + 1)
    items = [item("u1", long_text + str(index)) for index in range(3)] + [item("u2", "짧은 본문")]
    batches = assessment_batches(items)
    assert [[index for index, _ in batch] for batch in batches] == [[0], [1], [2], [3]]
    assert assessment_batches(items) == batches
    gateway = FakeGateway()
    outcome = upload(service(user_doc, gateway), *items)
    assert len(gateway.calls) == 4 and outcome.statuses == ("assessed",) * 4
    assert user_doc.security.get_state("d1").approval_state == "not_required"


def test_f10_pending_or_unstored_content_is_withheld_without_assessment(stores):
    published(stores, "undetermined")
    gateway = FakeGateway()
    check = service(stores, gateway).ensure_assessed("d1", [item("u2")], "direct_read", context(USER))
    assert check.statuses == ("unavailable",) and gateway.calls == []  # the document is not provided
    register(stores, "d2")
    upload_service = service(stores, FakeGateway("general"))
    upload_service.assess("d2", [item("u1", document_id="d2")], trigger="upload", requested_by=USER)
    check = upload_service.ensure_assessed("d2", [item("u2", document_id="d2", stored=False)], "direct_read",
                                           context(USER))
    assert check.statuses == ("withheld",)


def test_f10_concurrent_assessment_of_the_same_item_calls_the_model_once(stores):
    published(stores)
    changed = item("u2", "동시 판별")
    key = ("d1", item_lease_key(changed))  # #61 review N06: a lease per item
    other = stores.security.assessment_leases.acquire(key, "other-worker", timedelta(minutes=5))
    other_service = service(stores, FakeGateway("general"))

    def finish_other(seconds):  # the other caller finishes while this one waits for the item
        [assessment] = other_service._run_assessor(_run(other_service, stores), other_service._target(1, [changed]),
                                                   [changed])
        other_service.record(assessment, fencing_tokens=[other.fencing_token])
        stores.security.assessment_leases.release(key, other.fencing_token)

    gateway = FakeGateway()
    svc = service(stores, gateway, wait=finish_other)
    check = svc.ensure_assessed("d1", [changed], "direct_read", context(USER), generation=1)
    assert gateway.calls == [] and check.statuses == ("provisionable",)
    assert len(stores.security.list_assessments("d1")) == 2


def test_f04_overlapping_batches_share_each_items_lease_and_one_model_call(stores):
    """R15, #61 review N06: leases are per item, so callers whose batches overlap (another order, other items
    beside) never assess the same item at once; the model still gets the caller's order."""
    published(stores)
    first, second = item("u2", "가"), make_item(item("u2", "나").source_range, "table_value",
                                                 assessment_value("table_value", text="나"))
    keys = {name: ("d1", item_lease_key(target)) for name, target in (("first", first), ("second", second))}
    leases = {name: stores.security.assessment_leases.acquire(key, "other-worker", timedelta(minutes=5))
              for name, key in keys.items()}
    other_gateway = FakeGateway("general")
    other_service = service(stores, other_gateway)

    def finish_other(seconds):  # the other caller assessed [second, first] under the items' leases
        [assessment] = other_service._run_assessor(_run(other_service, stores),
                                                   other_service._target(1, [second, first]), [second, first])
        other_service.record(assessment, fencing_tokens=[leases["second"].fencing_token,
                                                         leases["first"].fencing_token])
        for name, lease in leases.items():
            stores.security.assessment_leases.release(keys[name], lease.fencing_token)

    gateway = FakeGateway()
    check = service(stores, gateway, wait=finish_other).ensure_assessed(
        "d1", [first, second], "direct_read", context(USER), generation=1)
    assert gateway.calls == [] and len(other_gateway.calls) == 1
    assert check.statuses == ("provisionable", "provisionable")
    assert [entry.evidence_kind for entry in other_gateway.calls[0].items] == ["table_value", "body_text"]
    assert len(stores.security.list_assessments("d1")) == 2


def _run(svc, stores):
    from indexer.security.service import _Run
    return _Run(stores.documents.get_document("d1"), "direct_read", USER, None, 1, None, None, None)


def test_f04_late_assessment_after_lease_expiry_is_rejected(stores):
    published(stores)
    changed = item("u2", "늦은 판별")
    key = ("d1", item_lease_key(changed))

    def expire(request):
        stores.clock.advance(minutes=6)
        stores.security.assessment_leases.acquire(key, "new-worker", timedelta(minutes=5))

    before = stores.security.get_state("d1")
    check = service(stores, FakeGateway("general", before=expire)).ensure_assessed(
        "d1", [changed], "direct_read", context(USER), generation=1)
    assert check.statuses == ("unavailable",)
    assert stores.security.get_state("d1") == before and len(stores.security.list_assessments("d1")) == 1


def test_i03_result_arriving_after_deletion_is_not_recorded(user_doc):
    """Appendix A case 38 (1-A part)."""
    gateway = FakeGateway("general", before=lambda request: user_doc.documents.mark_deleted("d1", USER))
    outcome = upload(service(user_doc, gateway), item("u1"))
    assert outcome.statuses == ("unavailable",) and user_doc.security.list_assessments("d1") == []


def test_i01_explicit_reassessment_uses_current_criteria_and_resumes_without_new_calls(stores):
    """R11: from_step = assess_security re-assesses assessed content; the same re-assessment resumes."""
    published(stores)
    svc = service(stores)
    svc.save_settings("새 기준", ADMIN)
    normal = FakeGateway()
    service(stores, normal).assess("d1", [item("u1")], trigger="reprocess", requested_by=USER, generation=2)
    assert normal.calls == []  # same content: reused without the explicit re-assessment

    crashing = FakeGateway("general", RuntimeError("worker crashed"))
    with pytest.raises(RuntimeError):
        service(stores, crashing).assess("d1", [item("u1"), item("u2")], trigger="reprocess", requested_by=USER,
                                         generation=2, reassessment_id="job-7")
    # revision 1 is the assessment mode the test runs under (`register`, #51), this save revision 2
    assert crashing.calls[0].criteria.additional_instructions_version == "2"
    resumed = FakeGateway("general")
    outcome = service(stores, resumed).assess("d1", [item("u1"), item("u2")], trigger="reprocess",
                                              requested_by=USER, generation=2, reassessment_id="job-7")
    assert [request.items[0].source_range.source_unit_ids for request in resumed.calls] == [["u2"]]
    assert len(outcome.recorded) == 1
    again = FakeGateway("general")
    service(stores, again).assess("d1", [item("u1"), item("u2")], trigger="reprocess", requested_by=USER,
                                  generation=2, reassessment_id="job-7")
    assert again.calls == []
    history = stores.security.list_assessments("d1")
    assert len(history) == 3 and history[1].criteria.additional_instructions_version == "2"
    assert history[1].previous_assessment_id == history[0].assessment_id
    later = FakeGateway("general", "general")
    service(stores, later).assess("d1", [item("u1"), item("u2")], trigger="reprocess", requested_by=USER,
                                  generation=2, reassessment_id="job-8")
    assert len(later.calls) == 2 and len(stores.security.list_assessments("d1")) == 5
    with pytest.raises(ValueError):
        svc.assess("d1", [item("u1")], trigger="upload", requested_by=USER, reassessment_id="job-9")


# --- I-02 decisions and settings --------------------------------------------------------------------------


def pending_failed(stores):
    register(stores)
    upload(service(stores, FakeGateway(AssessorReply(status="failed", error=make_error("DEADLINE_EXCEEDED", "t")))),
           item("u1"))
    return stores.security.get_state("d1")


def test_i02_admin_approves_failed_document_and_classification_stays(stores):
    """Appendix A cases 2, 3 and 7."""
    state = pending_failed(stores)
    approved = service(stores).decide(context(ADMIN), "d1", state.approval_basis_assessment_ids,
                                      state.state_version, "approved", "확인함")
    assert approved.approval_state == "approved" and approved.classification == "undetermined"
    document = DocumentFacts(stores.documents.get_document("d1").document)
    assert can_access(context(USER), None, document)  # the owner
    assert not can_access(context(OTHER_USER), None, document)  # not every User (case 3)
    assert can_access(context(ADMIN), None, document)
    # Approved failure is not sent back to pending by assessing other content (3.13 재사용).
    service(stores, FakeGateway("general")).ensure_assessed("d1", [item("u2")], "direct_read", context(USER))
    assert stores.security.get_state("d1").approval_state == "approved"
    assert service(stores).assessed("d1", [item("u1")]) == [True]


def test_i02_reject_and_permission(stores):
    state = pending_failed(stores)
    with pytest.raises(SecurityServiceError) as caught:
        service(stores).decide(context(USER), "d1", state.approval_basis_assessment_ids, state.state_version,
                               "approved", "self")
    assert caught.value.code == "PERMISSION_DENIED"
    outside = RequestContext.model_validate(context(ADMIN).model_dump() | {
        "access_scope": {"collection_ids": ["other"], "scope_version": "s2"}})
    with pytest.raises(SecurityServiceError) as caught:
        service(stores).decide(outside, "d1", state.approval_basis_assessment_ids, state.state_version, "approved", "x")
    assert caught.value.code == "DOCUMENT_NOT_FOUND"
    rejected = service(stores).decide(context(ADMIN), "d1", state.approval_basis_assessment_ids,
                                      state.state_version, "rejected", "보안 문서")
    assert rejected.approval_state == "rejected"


@pytest.mark.parametrize("case", ["old_version", "other_assessments", "not_pending", "deleted"])
def test_i02_stale_decisions(stores, case):
    state = pending_failed(stores)
    ids, version = state.approval_basis_assessment_ids, state.state_version
    svc = service(stores)
    if case == "old_version":
        version -= 1
    elif case == "other_assessments":
        ids = ["unknown"]
    elif case == "not_pending":
        svc.decide(context(ADMIN), "d1", ids, version, "approved", "first")
        version += 1
    else:
        stores.documents.mark_deleted("d1", USER)
    with pytest.raises(StoreError) as caught:
        svc.decide(context(ADMIN), "d1", ids, version, "approved", "late")
    assert caught.value.code == "SECURITY_DECISION_STALE"


def test_i02_deleted_document_history_is_not_returned_but_decision_stays_stale(stores):
    """R08: the review history of a deleted document is not found; a decision on it is still STALE."""
    state = pending_failed(stores)
    svc = service(stores)
    assessments, decisions = svc.review_history(context(ADMIN), "d1")
    assert len(assessments) == 1 and decisions == []
    stores.documents.mark_deleted("d1", USER)
    with pytest.raises(SecurityServiceError) as caught:
        svc.review_history(context(ADMIN), "d1")
    assert caught.value.code == "DOCUMENT_NOT_FOUND"
    with pytest.raises(StoreError) as caught:
        svc.decide(context(ADMIN), "d1", state.approval_basis_assessment_ids, state.state_version, "approved", "x")
    assert caught.value.code == "SECURITY_DECISION_STALE"


def test_i02_competing_decisions_record_one(stores):
    state = pending_failed(stores)
    svc = service(stores)
    svc.decide(context(ADMIN), "d1", state.approval_basis_assessment_ids, state.state_version, "approved", "a")
    with pytest.raises(StoreError):
        svc.decide(context(ADMIN), "d1", state.approval_basis_assessment_ids, state.state_version, "rejected", "b")
    assert len(stores.security.list_decisions("d1")) == 1


def test_i02_approval_signals_resume(stores):
    state = pending_failed(stores)
    signals = []
    svc = service(stores, on_approved=lambda document_id, new: signals.append((document_id, new.approval_state)))
    svc.decide(context(ADMIN), "d1", state.approval_basis_assessment_ids, state.state_version, "approved", "ok")
    assert signals == [("d1", "approved")]


def test_i02_settings_versions_are_recorded_and_old_records_kept(user_doc):
    """Appendix A case 5."""
    svc = service(user_doc, FakeGateway("general", "general"))
    first = svc.save_settings("금융 계좌 정보는 보안으로 본다", ADMIN)
    # revision 1 is the assessment mode the test runs under (`register`, #51)
    assert (first.base_instructions_version, first.additional_instructions_version) == ("base-1", "2")
    upload(svc, item("u1"))
    recorded = user_doc.security.list_assessments("d1")[0]
    assert recorded.criteria.additional_instructions_version == "2"
    assert recorded.criteria.base_version == "base-1"
    second = svc.save_settings("인사 정보도 보안으로 본다", ADMIN)
    assert second.additional_instructions_version == "3" and svc.settings() == second
    assert user_doc.security.list_assessments("d1")[0] == recorded  # no re-assessment, record unchanged
    assert svc.save_settings(None, ADMIN).additional_instructions_version is None
    assert svc.criteria()[0].additional_instructions_version is None
