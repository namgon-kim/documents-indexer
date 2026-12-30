"""Group 1 I-01·I-02 and plan F-10: the `security` service on memory and PostgreSQL stores.

Covers appendix A cases 1–3, 5 and 7 at service level (no real model calls: the assessor is a fake gateway).
"""
import pytest
from indexer.access import DocumentFacts, can_access
from indexer.contract.common import Actor, DataPolicy, RequestContext
from indexer.contract.errors import make_error
from indexer.contract.values import Completeness, SourceLocation, SourceRange
from indexer.security import (
    AssessmentDeferred,
    AssessorReply,
    BaseInstructions,
    SecurityService,
    SecurityServiceError,
    assessment_value,
    make_item,
)
from indexer.store.errors import StoreError, store_error
from indexer.store.registration import register_document

from tests.support.contract_suite import implementations
from tests.support.ingestion import use_mode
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


def item(unit="u1", text="본문", *, document_id="d1"):
    location = SourceLocation(document_id=document_id, source_unit_id=unit, unit_kind="page", page_number=1)
    source_range = SourceRange(document_id=document_id, source_unit_ids=[unit], source_locations=[location])
    return make_item(source_range, "body_text", assessment_value("body_text", text=text))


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
    return SecurityService(stores.security, stores.documents, BASE, gateway, clock=stores.clock.now, **options)


def register(stores, document_id="d1", *, owner=USER, policy=None):
    use_mode(stores, "document")
    document = meta(document_id, owner=owner)
    if policy:
        document = type(document).model_validate(document.model_dump() | {"data_policy": policy})
    register_document(stores.db, stores.documents, stores.security, document)


def judge(svc, *items, document_id="d1", trigger="upload", generation=1, **options):
    """The document's assessment over `items` as its content units."""
    return svc.assess_document(
        document_id, list(items), trigger=trigger, requested_by=USER, generation=generation,
        coverage=lambda judged: Completeness(state="complete", reasons=[]), **options)


@pytest.fixture
def user_doc(stores):
    register(stores)
    return stores


# --- I-01 the document's assessment -------------------------------------------------------------------------------

def test_i01_upload_by_approver_and_by_user(stores):
    register(stores, "d1", owner=ADMIN)
    judge(service(stores, FakeGateway("sensitive")), item("u1"))
    assert stores.security.get_state("d1").approval_state == "not_required"
    register(stores, "d2", owner=USER)
    judge(service(stores, FakeGateway("sensitive")), item("u1", document_id="d2"), document_id="d2")
    assert stores.security.get_state("d2").approval_state == "pending"  # appendix A case 1


def test_i01_output_outside_the_format_is_a_failed_assessment(user_doc):
    gateway = FakeGateway(AssessorReply(status="output", output={"classification": "secret", "findings": []}))
    outcome = judge(service(user_doc, gateway), item("u1"))
    recorded = user_doc.security.get_assessment(outcome.assessment_id)
    assert recorded.execution_status == "failed" and recorded.error.code == "SECURITY_OUTPUT_INVALID"
    assert user_doc.security.get_state("d1").approval_state == "pending"


def test_i01_findings_point_at_item_locations_without_excerpts(user_doc):
    output = {"classification": "sensitive", "confidence": 0.7,
              "findings": [{"category": "personal", "reason": "주민번호 형식", "item_indexes": [0]}]}
    outcome = judge(service(user_doc, FakeGateway(AssessorReply(status="output", output=output))), item("u1"))
    finding = user_doc.security.get_assessment(outcome.assessment_id).findings[0]
    assert finding.source_locations[0].source_unit_id == "u1" and finding.provenance.origin == "model_generated"
    assert "본문" not in str(user_doc.security.get_assessment(outcome.assessment_id).to_contract())


def test_i01_document_policy_denied_without_local_model_fails_and_waits(stores):
    register(stores, policy=DENIED)
    outcome = judge(service(stores, FakeGateway(AssessorReply(status="no_model"))), item("u1"))
    recorded = stores.security.get_assessment(outcome.assessment_id)
    assert recorded.execution_status == "failed" and recorded.error.code == "EXTERNAL_PROCESSING_DISABLED"
    assert stores.security.get_state("d1").approval_state == "pending"


def test_i01_upload_without_a_model_is_a_recorded_failure(user_doc):
    judge(service(user_doc, FakeGateway(AssessorReply(status="no_model", request_only=True))), item("u1"))
    assert user_doc.security.list_assessments("d1")[-1].execution_status == "failed"
    assert user_doc.security.get_state("d1").approval_state == "pending"


def test_i01_a_request_only_restriction_is_incomplete_and_not_recorded(user_doc):
    reply = AssessorReply(status="no_model", request_only=True)
    outcome = judge(service(user_doc, FakeGateway(reply)), item("u1"), trigger="reprocess",
                    request_policy=DataPolicy.model_validate(DENIED))
    assert outcome.status == "incomplete" and user_doc.security.list_assessments("d1") == []


def test_i03_result_arriving_after_deletion_is_not_recorded(user_doc):
    """Appendix A case 38 (1-A part)."""
    gateway = FakeGateway("general", before=lambda request: user_doc.documents.mark_deleted("d1", USER))
    outcome = judge(service(user_doc, gateway), item("u1"))
    assert outcome.status == "unavailable" and user_doc.security.list_assessments("d1") == []


def test_i01_explicit_reassessment_uses_current_criteria_and_resumes_without_new_calls(user_doc):
    """R11: from_step = assess_security judges the judged source again; the same re-assessment resumes."""
    judge(service(user_doc, FakeGateway("general")), item("u1"))
    svc = service(user_doc)
    svc.save_settings("새 기준", ADMIN)
    normal = FakeGateway()
    assert judge(service(user_doc, normal), item("u1"), trigger="reprocess").status == "reused" and normal.calls == []

    again = FakeGateway("general")
    judge(service(user_doc, again), item("u1"), trigger="reprocess", generation=2, reassessment_id="job-7")
    # revision 1 is the assessment mode the test runs under (`register`, #51), this save revision 2
    assert again.calls[0].criteria.additional_instructions_version == "2"
    resumed = FakeGateway("general")
    outcome = judge(service(user_doc, resumed), item("u1"), trigger="reprocess", generation=2,
                    reassessment_id="job-7")
    assert outcome.status == "reused" and resumed.calls == []
    history = user_doc.security.list_assessments("d1")
    assert len(history) == 2 and history[1].criteria.additional_instructions_version == "2"
    assert history[1].previous_assessment_id == history[0].assessment_id
    later = FakeGateway("general")
    judge(service(user_doc, later), item("u1"), trigger="reprocess", generation=2, reassessment_id="job-8")
    assert len(later.calls) == 1 and len(user_doc.security.list_assessments("d1")) == 3


# --- I-02 decisions and settings --------------------------------------------------------------------------


def pending_failed(stores):
    register(stores)
    judge(service(stores, FakeGateway(AssessorReply(status="failed", error=make_error("DEADLINE_EXCEEDED", "t")))),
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
    _, assessments, decisions = svc.review_snapshot(context(ADMIN), "d1")
    assert len(assessments) == 1 and decisions == []
    stores.documents.mark_deleted("d1", USER)
    with pytest.raises(SecurityServiceError) as caught:
        svc.review_snapshot(context(ADMIN), "d1")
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
    judge(svc, item("u1"))
    recorded = user_doc.security.list_assessments("d1")[0]
    assert recorded.criteria.additional_instructions_version == "2"
    assert recorded.criteria.base_version == "base-1"
    second = svc.save_settings("인사 정보도 보안으로 본다", ADMIN)
    assert second.additional_instructions_version == "3" and svc.settings() == second
    assert user_doc.security.list_assessments("d1")[0] == recorded  # no re-assessment, record unchanged
    assert svc.save_settings(None, ADMIN).additional_instructions_version is None
    assert svc.criteria()[0].additional_instructions_version is None


def test_a_deleted_document_is_not_provided_although_its_approval_would_leave_it_searchable(user_doc):
    svc = service(user_doc, FakeGateway("general"))
    judge(svc, item("u1"))
    assert svc.provisionable("d1")
    user_doc.documents.mark_deleted("d1", USER)
    assert not svc.provisionable("d1")


# --- recording ----------------------------------------------------------------------------------------------------

def test_a_state_that_changed_meanwhile_is_derived_again_before_the_record(user_doc, monkeypatch):
    record, conflicts = user_doc.security.record_assessment, [store_error("STATE_VERSION_MISMATCH", "changed")]

    def once(*args):
        if conflicts:
            raise conflicts.pop()
        return record(*args)

    monkeypatch.setattr(user_doc.security, "record_assessment", once)
    outcome = judge(service(user_doc, FakeGateway("general")), item("u1"))
    assert outcome.status == "assessed" and not conflicts
    assert len(user_doc.security.list_assessments("d1")) == 1


def test_the_lease_is_renewed_for_the_recording(user_doc, monkeypatch):
    """The judgment used four of the lease's five minutes and recording it takes two more."""
    record = user_doc.security.record_assessment

    def slow(*args):
        user_doc.clock.advance(minutes=2)
        return record(*args)

    monkeypatch.setattr(user_doc.security, "record_assessment", slow)
    gateway = FakeGateway("general", before=lambda request: user_doc.clock.advance(minutes=4))
    assert judge(service(user_doc, gateway), item("u1")).status == "assessed"


def test_a_final_failure_is_reused_like_a_success(user_doc):
    """3.13 재사용: a final judgment of this source, succeeded or failed, is not made again."""
    failed = FakeGateway(AssessorReply(status="failed", error=make_error("DEADLINE_EXCEEDED", "t")))
    first = judge(service(user_doc, failed), item("u1"))
    again = FakeGateway("general")
    outcome = judge(service(user_doc, again), item("u1"), trigger="reprocess", generation=2)
    assert (outcome.status, outcome.assessment_id, again.calls) == ("reused", first.assessment_id, [])


def test_a_unit_whose_confidence_is_unknown_leaves_the_records_confidence_unknown(user_doc):
    output = {"classification": "general", "findings": [], "items": [
        {"index": 0, "classification": "general", "confidence": None},
        {"index": 1, "classification": "general", "confidence": 0.9}]}
    outcome = judge(service(user_doc, FakeGateway(AssessorReply(status="output", output=output))),
                    item("u1", "가"), item("u2", "나"))
    assert user_doc.security.get_assessment(outcome.assessment_id).provenance.confidence is None


def test_a_settings_save_over_a_newer_revision_is_refused(user_doc):
    svc = service(user_doc)
    seen = svc.save_settings("첫 기준", ADMIN).updated_at
    user_doc.clock.advance(seconds=1)
    svc.save_settings("둘째 기준", ADMIN)
    with pytest.raises(SecurityServiceError) as caught:
        svc.save_settings("이전 편집", ADMIN, check_revision=True, expected_updated_at=seen)
    assert caught.value.code == "STATE_VERSION_MISMATCH"
    assert svc.settings().additional_instructions == "둘째 기준"


# --- after a person's decision (3.13 결합 4) -------------------------------------------------------------------------

def decide(stores, verdict):
    state = stores.security.get_state("d1")
    return service(stores).decide(context(ADMIN), "d1", state.approval_basis_assessment_ids, state.state_version,
                                  verdict, "checked")


@pytest.mark.parametrize("verdict", ["approved", "rejected"])
@pytest.mark.parametrize(("asked", "content"), [({"reassessment_id": "job-1"}, "본문"), ({}, "바뀐 본문"), ({}, "본문")])
def test_a_decided_document_is_not_judged_again(user_doc, verdict, asked, content):
    first = judge(service(user_doc, FakeGateway("sensitive")), item("u1"))
    decided = decide(user_doc, verdict)
    gateway = FakeGateway("general")
    outcome = judge(service(user_doc, gateway), item("u1", content), trigger="reprocess", generation=2, **asked)
    assert (outcome.status, outcome.assessment_id, gateway.calls) == ("reused", first.assessment_id, [])
    assert user_doc.security.get_state("d1") == decided and len(user_doc.security.list_assessments("d1")) == 1


@pytest.mark.parametrize("verdict", ["approved", "rejected"])
@pytest.mark.parametrize("late", ["general", "failed"])
def test_a_judgment_that_ends_after_the_decision_is_not_recorded(user_doc, verdict, late):
    first = judge(service(user_doc, FakeGateway("sensitive")), item("u1"))
    decided = []
    reply = late if late == "general" else AssessorReply(status="failed", error=make_error("INVALID_REQUEST", "no"))
    gateway = FakeGateway(reply, before=lambda request: decided.append(decide(user_doc, verdict)))
    outcome = judge(service(user_doc, gateway), item("u1"), trigger="reprocess", generation=2,
                    reassessment_id="job-1")
    assert (outcome.status, outcome.assessment_id) == ("reused", first.assessment_id)
    assert outcome.state == decided[0] == user_doc.security.get_state("d1")
    assert len(user_doc.security.list_assessments("d1")) == 1


def test_an_admin_changes_a_decision_both_ways(user_doc):
    judge(service(user_doc, FakeGateway("sensitive")), item("u1"))
    signals = []
    svc = service(user_doc, on_approved=lambda *_: signals.append("approved"),
                  on_rejected=lambda *_: signals.append("rejected"))
    for verdict in ("rejected", "approved", "rejected"):
        state = user_doc.security.get_state("d1")
        svc.decide(context(ADMIN), "d1", state.approval_basis_assessment_ids, state.state_version, verdict, "r")
        assert svc.provisionable("d1") == (verdict == "approved")
    assert signals == ["rejected", "approved", "rejected"]


# --- reuse before a decision (3.13 재사용) --------------------------------------------------------------------------

FIRST = [("u1", "가"), ("u2", "나")]


def units_of(pairs):
    return [item(unit, text) for unit, text in pairs]


@pytest.mark.parametrize("verdict", ["general", "sensitive"])  # undecided: `not_required` and `pending`
@pytest.mark.parametrize("pairs", [FIRST, list(reversed(FIRST)), [("u9", "가"), ("u8", "나")]])
def test_an_undecided_document_read_with_the_same_content_keeps_its_judgment(user_doc, verdict, pairs):
    first = judge(service(user_doc, FakeGateway(verdict)), *units_of(FIRST))
    gateway = FakeGateway("general")
    outcome = judge(service(user_doc, gateway), *units_of(pairs), trigger="reprocess", generation=2)
    assert (outcome.status, outcome.assessment_id, gateway.calls) == ("reused", first.assessment_id, [])


@pytest.mark.parametrize("pairs", [
    [("u1", "가"), ("u2", "다")],               # changed
    [("u1", "가"), ("u2", "나"), ("u3", "다")],  # new
    [("u1", "가")],                             # gone
    [("u1", "가"), ("u2", "나"), ("u3", "나")],  # the same content once more
])
@pytest.mark.parametrize("verdict", ["general", "sensitive"])
def test_an_undecided_document_read_with_other_content_is_judged_again(user_doc, verdict, pairs):
    judge(service(user_doc, FakeGateway(verdict)), *units_of(FIRST))
    gateway = FakeGateway("general")
    outcome = judge(service(user_doc, gateway), *units_of(pairs), trigger="reprocess", generation=2)
    assert outcome.status == "assessed" and len(gateway.calls) == 1
    assert user_doc.security.get_state("d1").approval_state == "not_required"  # the new judgment's
    assert user_doc.security.get_state("d1").latest_assessment_id == outcome.assessment_id


def test_a_failed_judgment_of_the_same_content_is_not_made_again(user_doc):
    """A unit without a result was sent all the same, so it does not make the content another."""
    output = {"classification": "general", "findings": [], "items": [{"index": 0, "classification": "general"}]}
    failed = AssessorReply(status="output", output=output,
                           failures={1: make_error("SECURITY_INPUT_TOO_LARGE", "big", category="limit_exceeded")})
    judge(service(user_doc, FakeGateway(failed)), *units_of(FIRST))
    gateway = FakeGateway("general")
    assert judge(service(user_doc, gateway), *units_of(FIRST), trigger="reprocess").status == "reused"
    assert gateway.calls == []


def test_content_that_returns_to_an_earlier_reading_is_judged_again(user_doc):
    """Only the latest judgment stands: the state follows it."""
    for number, text in enumerate(["가", "나", "가"]):
        gateway = FakeGateway("general")
        judge(service(user_doc, gateway), item("u1", text), trigger="reprocess", generation=number + 1)
        assert len(gateway.calls) == 1


def test_a_resumed_reassessment_that_reads_other_content_judges_it(user_doc):
    asked = {"trigger": "reprocess", "generation": 2, "reassessment_id": "job-1"}
    for text, calls in (("가", 1), ("가", 0), ("나", 1), ("가", 1), ("나", 1)):
        gateway = FakeGateway("general")
        assert judge(service(user_doc, gateway), item("u1", text), **asked).status in ("assessed", "reused")
        assert len(gateway.calls) == calls, text


def test_the_retry_of_a_deferred_judgment_judges_the_content_it_reads(user_doc):
    judge(service(user_doc, FakeGateway("general")), item("u1", "가"))
    down = AssessorReply(status="failed", error=make_error("DEPENDENCY_UNAVAILABLE", "down"))
    with pytest.raises(AssessmentDeferred):
        judge(service(user_doc, FakeGateway(down)), item("u1", "나"), trigger="reprocess", defer_transient=True)
    retry = FakeGateway("sensitive")
    assert judge(service(user_doc, retry), item("u1", "나"), trigger="reprocess").status == "assessed"
    after = FakeGateway("general")
    assert judge(service(user_doc, after), item("u1", "나"), trigger="reprocess").status == "reused"
    assert len(retry.calls) == 1 and after.calls == []


@pytest.mark.parametrize("verdict", ["approved", "rejected"])
def test_a_decision_made_while_changed_content_is_judged_stands(user_doc, verdict):
    first = judge(service(user_doc, FakeGateway("sensitive")), item("u1", "가"))
    gateway = FakeGateway("general", before=lambda request: decide(user_doc, verdict))
    outcome = judge(service(user_doc, gateway), item("u1", "나"), trigger="reprocess", generation=2)
    assert (outcome.status, outcome.assessment_id) == ("reused", first.assessment_id)
    assert user_doc.security.get_state("d1").approval_state == verdict


def test_a_decision_on_a_view_that_changed_content_replaced_is_stale(user_doc):
    judge(service(user_doc, FakeGateway("sensitive")), item("u1", "가"))
    seen = user_doc.security.get_state("d1")
    judge(service(user_doc, FakeGateway("sensitive")), item("u1", "나"), trigger="reprocess", generation=2)
    with pytest.raises(StoreError) as caught:
        service(user_doc).decide(context(ADMIN), "d1", seen.approval_basis_assessment_ids, seen.state_version,
                                 "approved", "late")
    assert caught.value.code == "SECURITY_DECISION_STALE"


def test_a_question_only_composition_takes_no_base_instructions(user_doc):
    """The API's and `run-worker`'s provision check (contract 3.13 #51) assesses nothing: it is built without base
    instructions, and whatever would need them says so. An assessor without them cannot be composed."""
    stores = user_doc
    questions = SecurityService(stores.security, stores.documents)
    questions.provisionable("d1")  # the provision check needs no instructions
    with pytest.raises(RuntimeError, match="base instructions"):
        questions.criteria()
    with pytest.raises(ValueError, match="base instructions"):
        SecurityService(stores.security, stores.documents, assessor=FakeGateway("general"))


def test_a_resumed_reassessment_reuses_its_record_of_content_it_had_read_before(user_doc):
    """One job reads X, then Y, then X again: its third record stands for a run resumed after it."""
    gateway = FakeGateway()
    svc = service(user_doc, gateway)
    asked = {"trigger": "reprocess", "generation": 2, "reassessment_id": "job-1"}
    for text in ("X", "Y", "X"):
        judge(svc, item("u1", text), **asked)
    for _ in range(2):
        assert judge(svc, item("u1", "X"), **asked).status == "reused"
    assert len(gateway.calls) == 3 and len(user_doc.security.list_assessments("d1")) == 3
