"""Plan F-05: contract 4.9 access judgments, structure 1.3 role table and appendix A cases 1·3·6·8·9."""
from datetime import UTC, datetime
from itertools import product

import pytest
from indexer.access import (
    DocumentFacts,
    build_access_filter,
    build_status_view,
    can_access,
    can_access_all,
    can_provide_source,
    can_review_approval,
    can_view_status,
    check_change_request,
    check_direct_access,
    compute_excluded_document_ids,
    is_processing,
    narrow_requested_scope,
    not_found_error,
    permission_denied_error,
    visible_duplicate_candidates,
)
from indexer.contract.access import AccessFilterRequested
from indexer.contract.common import AccessScope, Actor, DataPolicy, RequestContext
from indexer.contract.documents import Document, DocumentParent, DocumentRetention, SourceFile
from indexer.contract.errors import Error, ErrorCategory
from indexer.contract.ingestion import (
    DocumentFailure,
    DocumentProcessingState,
    DocumentSecurityState,
    ProcessingPause,
)
from indexer.contract.values import Completeness

NOW = datetime(2026, 11, 30, tzinfo=UTC)
APPROVALS = ("not_evaluated", "not_required", "pending", "approved", "rejected")
POLICY = DataPolicy(external_transfer="allowed", policy_version="p1")


def ctx(role="user", user="u1", *, collections=None, documents=None, tags=("team",)):
    return RequestContext(
        actor=Actor(actor_type="user", user_id=user, role=role),
        access_scope=AccessScope(scope_version="s1", **{
            key: list(value) for key, value in (("collection_ids", collections), ("document_ids", documents),
                                                ("access_tags", tags)) if value is not None}),
        data_policy=POLICY)


def make_doc(doc_id="d1", *, owner="u1", owner_role="user", approval="not_required", classification="general",
             collection="c1", access_tags=("team",), tags=(), parent=None):
    return Document(
        document_id=doc_id, collection_id=collection, tags=list(tags), title=None,
        file=SourceFile(file_name=f"{doc_id}.pdf", media_type="application/pdf", size_bytes=1, sha256="0" * 64,
                        object_key=f"objects/{doc_id}"),
        format="pdf",
        parent=DocumentParent(document_id=parent, attachment_path=["a.pdf"]) if parent else None,
        category_segments=None, validity="unknown", effective_date=None, language=None,
        access_tags=list(access_tags), data_policy=POLICY,
        owner=Actor(actor_type="user", user_id=owner, role=owner_role) if owner else None,
        security=DocumentSecurityState(
            classification=classification, assessment_coverage=Completeness(state="complete", reasons=[]),
            assessment_state="succeeded", latest_assessment_id=None, approval_state=approval,
            approval_basis_assessment_ids=[], state_version=1, updated_at=NOW),
        created_at=NOW, retention=DocumentRetention(retention_expires_at=None, legal_hold=False))


def facts(doc_id="d1", *, deleted=False, phase="completed", jobs=(), generation=1, paused=False, failure=None,
          **doc_kwargs):
    processing = DocumentProcessingState(
        document_id=doc_id, phase=phase, refinement_progress=None, region_status_counts={}, quality_warnings=[],
        failure=failure, updated_at=NOW,
        pause=ProcessingPause(requested_by=Actor(actor_type="user", user_id="u1", role="user"),
                              requested_at=NOW) if paused else None)
    return DocumentFacts(document=make_doc(doc_id, **doc_kwargs), deleted_at=NOW if deleted else None,
                         processing=processing, active_generation=generation, job_statuses=tuple(jobs))


# Structure 1.3 function table as a role × document state matrix (plan F-05 완료 확인)

MATRIX = list(product(("admin", "manager", "user"), (True, False), APPROVALS, (False, True), (True, False),
                      ("standalone", "child", "child_parent_pending")))


@pytest.mark.parametrize(("role", "own", "approval", "deleted", "in_scope", "family"), MATRIX)
def test_structure_1_3_role_matrix(role, own, approval, deleted, in_scope, family):
    requester = ctx(role, "me")
    owner = "me" if own else "someone"
    access_tags = ("team",) if in_scope else ("other",)
    parent = None
    if family == "standalone":
        doc = facts("d1", owner=owner, approval=approval, deleted=deleted, access_tags=access_tags)
    else:
        parent_approval = "pending" if family == "child_parent_pending" else "not_required"
        parent = facts("p1", owner=owner, approval=parent_approval)
        doc = facts("d1", owner=owner, approval=approval, deleted=deleted, access_tags=access_tags, parent="p1")

    managing = role in ("admin", "manager")
    present = not deleted and in_scope
    searchable_state = approval in ("not_required", "approved")
    parent_ok = family != "child_parent_pending"
    expected_access = present and searchable_state and (own or managing) and parent_ok

    # 일반·보안 문서 검색: owner or Admin·팀장, approval and publication conditions, never pending (owner included).
    assert can_access(requester, None, doc, parent) is expected_access
    # 개별 원본 열람·다운로드: owner or Admin·팀장, independent of approval (pending included).
    assert can_provide_source(requester, doc, parent) is (present and (own or managing))
    # 진행 상태 확인: owner, approval permission, or can_access.
    assert can_view_status(requester, doc, parent) is (present and (own or managing or expected_access))
    # 승인 검토: Admin·팀장 only, no team restriction.
    assert can_review_approval(requester, doc) is (present and managing)


def test_owner_unknown_never_matches():
    legacy = facts(owner=None)
    context = ctx("user", "u1")
    assert not can_access(context, None, legacy)
    assert not can_provide_source(context, legacy)
    assert not can_view_status(context, legacy)
    assert can_access(ctx("admin", "a1"), None, legacy)
    assert can_provide_source(ctx("manager", "m1"), legacy)


def test_owner_match_ignores_classification():
    for classification in ("general", "sensitive", "undetermined"):
        doc = facts(classification=classification, approval="approved")
        assert can_access(ctx("user", "u1"), None, doc)
        assert not can_access(ctx("user", "u2"), None, doc)


def test_access_scope_conditions_are_anded_and_empty_list_restricts():
    doc = facts(collection="c1", access_tags=("a", "b"))
    assert can_access(ctx(tags=("b", "z")), None, doc)
    assert not can_access(ctx(tags=()), None, doc)
    assert can_access(ctx(tags=None, collections=("c1",)), None, doc)
    assert not can_access(ctx(tags=("a",), collections=("c2",)), None, doc)
    assert not can_access(ctx(tags=("a",), documents=("other",)), None, doc)
    assert can_access(ctx(tags=("a",), documents=("d1",), collections=("c1",)), None, doc)


def test_requested_scope_applies_to_the_document_not_its_parent():
    parent = facts("p1", collection="c1", tags=("x",))
    child = facts("d1", collection="c1", tags=("y", "z"), parent="p1")
    only_child = AccessFilterRequested(document_ids=["d1"])
    assert can_access(ctx(), only_child, child, parent)
    assert not can_access(ctx(), AccessFilterRequested(document_ids=["p1"]), child, parent)
    assert can_access(ctx(), AccessFilterRequested(tags=["z", "q"]), child, parent)
    assert not can_access(ctx(), AccessFilterRequested(tags=["x"]), child, parent)
    assert not can_access(ctx(), AccessFilterRequested(collection_ids=["c2"]), child, parent)


@pytest.mark.parametrize("parent", [
    None,
    facts("p1", deleted=True),
    facts("p1", access_tags=("other",)),
    facts("p1", approval="rejected"),
    facts("p1", owner="u2"),
    facts("p2"),
])
def test_child_requires_its_parent(parent):
    child = facts("d1", parent="p1")
    assert not can_access(ctx(), None, child, parent)


def test_source_provision_family_rules():
    owner = ctx("user", "u1")
    pending_child = facts("c1", approval="pending", parent="p1")
    rejected_parent = facts("p1", approval="rejected")
    assert can_provide_source(owner, pending_child, rejected_parent)
    assert not can_provide_source(owner, pending_child, None)
    assert not can_provide_source(owner, pending_child, facts("p1", access_tags=("other",)))
    foreign_child = facts("c2", owner="u2", parent="p1")
    assert not can_provide_source(owner, facts("p1"), contained=[foreign_child])
    assert can_provide_source(ctx("manager", "m1"), facts("p1"), contained=[foreign_child])
    assert not can_provide_source(owner, facts("p1"), contained=[facts("c3", deleted=True, parent="p1")])
    # Search access does not replace download permission: unpublished, failed, pending all still provide to owner.
    assert can_provide_source(owner, facts(phase="assessing_security", approval="pending", generation=None))


def test_status_view_fields_and_no_internal_objects():
    failure = DocumentFailure(reason="encrypted", user_action="reupload_decrypted",
                              error=Error(code="ENCRYPTED_FILE", category="unsupported", message="m",
                                          retryable=False, details={"secret": "x"}))
    doc = facts(phase="failed", failure=failure, generation=None, approval="pending", paused=True)
    view = build_status_view(ctx("user", "u1"), doc)
    data = view.to_contract()
    assert set(data) == {"document_id", "file_name", "phase", "refinement_progress", "searchable", "paused",
                         "failure", "assessment_state", "approval_state", "updated_at"}
    assert data["failure"] == {"reason": "encrypted", "user_action": "reupload_decrypted"}
    assert data["searchable"] is False and data["paused"] is True and data["approval_state"] == "pending"
    assert build_status_view(ctx("user", "u2"), doc) is None
    published = build_status_view(ctx("admin", "a1"), facts(generation=3))
    assert published.searchable is True and published.approval_state == "not_required"
    assert build_status_view(ctx("user", "u1"), facts(generation=None)).searchable is False


def test_status_view_requires_processing_state():
    with pytest.raises(ValueError):
        build_status_view(ctx(), DocumentFacts(document=make_doc()))


# Change requests (contract 4.9, 3.14; plan F-05 처리 중 판정)

PROCESSING = ("uploaded", "inspecting", "assessing_security", "extracting", "refining", "held_for_review")
FINISHED = ("basic_published", "completed")


def code(error):
    return error.code if error else None


def test_change_request_on_invisible_document_is_not_found():
    hidden = facts(owner="u2")
    assert check_change_request(ctx("user", "u1"), "set_tags", hidden) == not_found_error()
    assert check_change_request(ctx("user", "u1"), "cancel", facts(deleted=True)) == not_found_error()
    # The owner of a pending document still sees it through the status path.
    assert check_change_request(ctx("user", "u1"), "cancel", facts(approval="pending")) is None


@pytest.mark.parametrize("approval", ["pending", "rejected"])
@pytest.mark.parametrize("action", ["pause", "resume", "retry", "reprocess"])
def test_pending_or_rejected_accepts_only_cancel(approval, action):
    doc = facts(approval=approval, phase="assessing_security")
    error = check_change_request(ctx("manager", "m1"), action, doc)
    assert code(error) == "SECURITY_APPROVAL_REQUIRED" and error.category == ErrorCategory.CONFLICT
    assert check_change_request(ctx("manager", "m1"), "cancel", doc) is None


@pytest.mark.parametrize("action", ["set_access_tags", "persist"])
@pytest.mark.parametrize("phase", PROCESSING)
def test_access_change_rejected_while_processing(action, phase):
    error = check_change_request(ctx(), action, facts(phase=phase))
    assert code(error) == "CONTROL_NOT_ALLOWED" and error.category == ErrorCategory.CONFLICT


@pytest.mark.parametrize("action", ["set_access_tags", "persist"])
@pytest.mark.parametrize("phase", FINISHED)
def test_access_change_accepted_when_finished(action, phase):
    assert check_change_request(ctx(), action, facts(phase=phase, jobs=("succeeded", "cancelled"))) is None


@pytest.mark.parametrize("status", ["queued", "leased", "retry_wait", "paused"])
def test_unfinished_job_means_processing(status):
    assert is_processing(facts(phase="basic_published", jobs=(status,)))
    assert code(check_change_request(ctx(), "set_access_tags", facts(phase="completed", jobs=(status,)))) \
        == "CONTROL_NOT_ALLOWED"


def test_failed_is_finished_only_without_unfinished_jobs():
    assert not is_processing(facts(phase="failed", failure=_failure(), jobs=("failed",)))
    assert is_processing(facts(phase="failed", failure=_failure(), jobs=("retry_wait",)))


def test_unknown_job_status_is_rejected():
    with pytest.raises(ValueError):
        is_processing(facts(jobs=("running",)))


def test_other_changes_are_allowed_while_processing():
    for action in ("pause", "resume", "reprocess", "cancel", "set_tags", "set_revision"):
        assert check_change_request(ctx(), action, facts(phase="refining")) is None


def test_approval_gate_comes_before_processing_rule():
    doc = facts(phase="assessing_security", approval="pending")
    assert code(check_change_request(ctx(), "reprocess", doc)) == "SECURITY_APPROVAL_REQUIRED"
    assert code(check_change_request(ctx(), "set_access_tags", doc)) == "CONTROL_NOT_ALLOWED"


def test_inherited_access_tags_are_all_or_nothing():
    parent = facts("p1")
    done = facts("c1", parent="p1")
    busy = facts("c2", parent="p1", phase="extracting")
    assert check_change_request(ctx(), "set_access_tags", parent, inheritors=[done]) is None
    assert code(check_change_request(ctx(), "set_access_tags", parent, inheritors=[done, busy])) \
        == "CONTROL_NOT_ALLOWED"
    with pytest.raises(ValueError):
        check_change_request(ctx(), "set_access_tags", parent, inheritors=[facts("x1", parent="p9")])


# Prefilter (contract 4.9 사전 필터)


def test_access_filter_contract_shape():
    requested = AccessFilterRequested(tags=["x"])
    user_filter = build_access_filter(ctx("user", "u1"), requested, ["d2", "d1", "d2"])
    assert user_filter.to_contract() == {
        "scope": {"access_tags": ["team"], "scope_version": "s1"}, "requested": {"tags": ["x"]},
        "user_id": "u1", "can_access_other_documents": False, "excluded_document_ids": ["d1", "d2"]}
    assert build_access_filter(ctx("manager", "m1"), None, []).can_access_other_documents is True
    assert build_access_filter(ctx("manager", "m1"), None, []).requested == AccessFilterRequested()


def test_excluded_document_ids_use_current_state():
    accessible = facts("d1", owner="a1", owner_role="admin", classification="sensitive")
    unsynced = [accessible, facts("d2", deleted=True), facts("d3", approval="pending"),
                facts("d4", access_tags=("revoked",)), facts("c1", parent="p1")]
    excluded = compute_excluded_document_ids(ctx("admin", "a1"), unsynced, run_excluded=["d9"],
                                             parents={"p1": facts("p1", approval="rejected")})
    # A security change alone does not hide a document that is still accessible.
    assert excluded == ["c1", "d2", "d3", "d4", "d9"]


# Appendix A cases at judgment level


def test_case_1_user_sensitive_document_not_searched_before_approval():
    doc = facts(classification="sensitive", approval="pending", generation=1)
    for context in (ctx("user", "u1"), ctx("user", "u2"), ctx("admin", "a1"), ctx("manager", "m1")):
        assert not can_access(context, None, doc)
        assert doc.document_id not in narrow_requested_scope(context, AccessFilterRequested(), [doc])
    assert can_review_approval(ctx("manager", "m1"), doc)


@pytest.mark.parametrize("classification", ["undetermined", "sensitive"])
def test_case_3_approval_does_not_publish_to_all_users(classification):
    doc = facts(classification=classification, approval="approved")
    assert can_access(ctx("user", "u1"), None, doc)
    assert can_access(ctx("manager", "m1"), None, doc)
    assert not can_access(ctx("user", "u2"), None, doc)


def test_case_6_no_access_change_during_processing():
    for phase in PROCESSING:
        assert code(check_change_request(ctx("admin", "a1"), "set_access_tags", facts(phase=phase))) \
            == "CONTROL_NOT_ALLOWED"
    parent = facts("p1")
    child = facts("c1", parent="p1", phase="refining")
    assert code(check_change_request(ctx("admin", "a1"), "persist", parent, inheritors=[child])) \
        == "CONTROL_NOT_ALLOWED"


def test_case_8_inaccessible_documents_are_dropped_silently():
    requested = AccessFilterRequested(document_ids=["d1", "d2", "d3", "missing"])
    candidates = [facts("d1"), facts("d2", owner="u2"), facts("d3", approval="pending")]
    assert narrow_requested_scope(ctx("user", "u1"), requested, candidates) == ["d1"]
    assert narrow_requested_scope(ctx("user", "u1"), requested, candidates[1:]) == []


def test_case_9_relations_and_derived_results_need_every_source():
    docs = {"d1": facts("d1"), "d2": facts("d2", owner="u2"), "c1": facts("c1", parent="p1"),
            "p1": facts("p1", approval="pending")}
    user = ctx("user", "u1")
    assert can_access_all(user, ["d1"], docs)
    assert not can_access_all(user, ["d1", "d2"], docs)
    assert not can_access_all(user, ["d1", "unknown"], docs)
    assert not can_access_all(user, ["c1"], docs)
    assert not can_access_all(user, [], docs)


# Non-disclosure (contract 1.8, 4.9, 10.5)


def test_missing_and_inaccessible_give_identical_errors():
    user = ctx("user", "u1")
    for kind in ("document", "evidence"):
        missing = check_direct_access(user, None, kind=kind)
        hidden = check_direct_access(user, facts(owner="u2"), kind=kind)
        pending = check_direct_access(user, facts(approval="pending"), kind=kind)
        assert missing == hidden == pending == not_found_error(kind)
        assert missing.category == ErrorCategory.NOT_FOUND and missing.details is None
    assert check_direct_access(user, facts()) is None
    assert permission_denied_error().category == ErrorCategory.POLICY_DENIED


def test_duplicate_candidates_use_status_judgment():
    candidates = [facts("d1", approval="pending", phase="assessing_security"), facts("d2", owner="u2"),
                  facts("d3", phase="deleting"), facts("d4", deleted=True)]
    visible = visible_duplicate_candidates(ctx("user", "u1"), candidates)
    assert [item.document_id for item in visible] == ["d1"]


def _failure():
    return DocumentFailure(reason="corrupted", user_action="contact_operator",
                           error=Error(code="INVALID_FORMAT", category="invalid_request", message="m", retryable=False))
