"""Security approval review and assessment settings endpoints (contract 3.13, 4.9, 10.2) on memory and
PostgreSQL stores with the fake keyword assessor."""
import base64
import json

import pytest
from indexer.config import Config
from indexer.contract.common import Actor

from apps.api.main import create_app
from tests.support.api import ACCESS_KEY, Api, error_of, signed_in, without_request_id
from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, OTHER, USER, context, docx_bytes, memory_world, postgres_world

world = implementations(memory=memory_world, postgres=postgres_world)
MANAGER = Actor(actor_type="user", user_id="m1", role="manager")


@pytest.fixture
def api(world, tmp_path):
    app = create_app(Config(tmp_path / "data", access_key="k" * 32, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)
    client, csrf = signed_in(app)
    yield Api(client, csrf)
    client.__exit__(None, None, None)


def pending_document(api, world) -> str:
    document_id = api.upload(docx_bytes("기밀 계약 조건"), name="기밀.docx").json()["document_id"]
    world.run()
    return document_id


def test_review_list_and_detail_are_for_approvers(api, world):
    document_id = pending_document(api, world)
    listed = api.get("/v1/security-reviews", MANAGER)
    assert listed.status_code == 200
    [item] = listed.json()["items"]
    assert item["document_id"] == document_id and item["file_name"] == "기밀.docx"
    assert item["owner"]["user_id"] == USER.user_id and item["security"]["approval_state"] == "pending"
    assert item["latest_assessment"]["classification"] == "sensitive"
    detail = api.get(f"/v1/documents/{document_id}/security", ADMIN).json()
    assert detail["state"]["approval_state"] == "pending" and detail["assessments"] and detail["decisions"] == []
    # one record per classification of the call's items (#61 review N02): the sensitive one carries the finding
    assert [finding["category"] for assessment in detail["assessments"] for finding in assessment["findings"]] == [
        "confidential"]
    # Users (the uploader included) have no document_approval: a feature permission, so 403.
    for actor in (USER, OTHER):
        error_of(api.get("/v1/security-reviews", actor), 403, "PERMISSION_DENIED")
        error_of(api.get(f"/v1/documents/{document_id}/security", actor), 403, "PERMISSION_DENIED")
    assert api.get("/v1/security-reviews?approval_state=approved", ADMIN).json()["items"] == []


def test_decision_approves_and_resumes_and_stale_decisions_are_refused(api, world):
    document_id = pending_document(api, world)
    state = api.get(f"/v1/documents/{document_id}/security", ADMIN).json()["state"]
    path = f"/v1/documents/{document_id}/security/decisions"
    stale = api.send("POST", path, ADMIN, assessment_ids=state["approval_basis_assessment_ids"],
                     expected_state_version=state["state_version"] - 1, decision="approved", reason="확인")
    error_of(stale, 409, "SECURITY_DECISION_STALE")
    error_of(api.send("POST", path, USER, assessment_ids=state["approval_basis_assessment_ids"],
                      expected_state_version=state["state_version"], decision="approved", reason="x"),
             403, "PERMISSION_DENIED")
    error_of(api.send("POST", path, ADMIN, assessment_ids=state["approval_basis_assessment_ids"],
                      expected_state_version=state["state_version"], decision="approved", reason=""),
             422, "INVALID_REQUEST")
    approved = api.send("POST", path, ADMIN, assessment_ids=state["approval_basis_assessment_ids"],
                        expected_state_version=state["state_version"], decision="approved", reason="업무 문서 확인")
    assert approved.status_code == 200, approved.text
    assert approved.json()["approval_state"] == "approved" and approved.json()["phase"] == "extracting"
    again = api.send("POST", path, ADMIN, assessment_ids=state["approval_basis_assessment_ids"],
                     expected_state_version=state["state_version"], decision="rejected", reason="다시")
    error_of(again, 409, "SECURITY_DECISION_STALE")  # the state moved since it was read
    world.run()
    view = api.get(f"/v1/documents/{document_id}/processing").json()
    assert view["phase"] == "basic_published" and view["searchable"] is True
    # Approval does not open the document to other users (case 3).
    error_of(api.get(f"/v1/documents/{document_id}/processing", OTHER), 404, "DOCUMENT_NOT_FOUND")
    decisions = api.get(f"/v1/documents/{document_id}/security", ADMIN).json()["decisions"]
    assert [item["decision"] for item in decisions] == ["approved"]


def test_an_admin_turns_an_approval_into_a_rejection_and_back(api, world):
    document_id = pending_document(api, world)
    path = f"/v1/documents/{document_id}/security/decisions"
    for verdict in ("approved", "rejected", "approved"):
        state = api.get(f"/v1/documents/{document_id}/security", ADMIN).json()["state"]
        changed = api.send("POST", path, ADMIN, assessment_ids=state["approval_basis_assessment_ids"],
                           expected_state_version=state["state_version"], decision=verdict, reason="변경")
        assert changed.status_code == 200, changed.text
        assert changed.json()["approval_state"] == verdict
        listed = api.get(f"/v1/security-reviews?approval_state={verdict}", ADMIN).json()["items"]
        assert [item["document_id"] for item in listed] == [document_id]


def test_review_outside_the_front_end_scope_is_not_found(api, world):
    document_id = pending_document(api, world)
    other_scope = context(ADMIN, collections=("c2",)).model_dump(mode="json")
    header = base64.b64encode(json.dumps(other_scope).encode()).decode()
    hidden = api.client.get(f"/v1/documents/{document_id}/security",
                            headers={**api.headers(), "X-Request-Context": header})
    missing = api.client.get("/v1/documents/00000000-0000-7000-8000-000000000000/security",
                             headers={**api.headers(), "X-Request-Context": header})
    error_of(hidden, 404, "DOCUMENT_NOT_FOUND")
    assert without_request_id(hidden) == without_request_id(missing)


def test_assessment_settings_keep_versions(api, world):
    initial = api.client.get("/v1/security-assessment-settings", headers=api.headers())
    assert initial.status_code == 200
    assert initial.json()["base_instructions_version"] == "base-1" and initial.json()["updated_at"] is None
    saved = api.send("PUT", "/v1/security-assessment-settings", ADMIN, additional_instructions="사번은 보안 요소")
    assert saved.status_code == 200, saved.text
    first = saved.json()["additional_instructions_version"]
    assert saved.json()["additional_instructions"] == "사번은 보안 요소" and first
    second = api.send("PUT", "/v1/security-assessment-settings", ADMIN, additional_instructions="계좌번호도")
    assert second.json()["additional_instructions_version"] != first
    cleared = api.send("PUT", "/v1/security-assessment-settings", ADMIN, additional_instructions=None)
    assert cleared.json()["additional_instructions"] is None
    assert cleared.json()["additional_instructions_version"] is None
    # Settings access check of 10.1: an embed token is refused.
    embedded = api.client.get("/v1/security-assessment-settings", headers={"Authorization": "Bearer x"})
    error_of(embedded, 403, "SETTINGS_FORBIDDEN")


def test_assessment_settings_stale_edits_do_not_replace_current_instructions(api, world):
    path = "/v1/security-assessment-settings"
    first = api.send("PUT", path, ADMIN, additional_instructions="첫 번째", expected_updated_at=None)
    assert first.status_code == 200, first.text
    error_of(api.send("PUT", path, ADMIN, additional_instructions="중복 신규 저장", expected_updated_at=None),
             409, "STATE_VERSION_MISMATCH")
    revision = first.json()["updated_at"]
    second = api.send("PUT", path, ADMIN, additional_instructions=None, expected_updated_at=revision)
    assert second.status_code == 200, second.text
    assert second.json()["updated_at"] != revision
    error_of(api.send("PUT", path, ADMIN, additional_instructions="이전 편집", expected_updated_at=revision),
             409, "STATE_VERSION_MISMATCH")
    assert api.client.get(path, headers=api.headers()).json()["additional_instructions"] is None


def test_an_api_without_the_base_instructions_holds_none_and_saves_no_settings(tmp_path):
    """Contract 3.13: the base instructions are the product's; a process without the file has no version of them to
    judge or save with, and composes its security service without a stand-in."""
    app = create_app(Config(tmp_path / "data", access_key=ACCESS_KEY, web_dir=tmp_path / "no-web"))
    client, csrf = signed_in(app)
    api = Api(client, csrf)
    try:
        with pytest.raises(RuntimeError, match="base instructions"):
            app.state.services.ingestion.security.criteria()
        view = api.client.get("/v1/security-assessment-settings", headers=api.headers())
        assert view.status_code == 200 and view.json()["base_instructions_version"] == "not-loaded"
        error_of(api.send("PUT", "/v1/security-assessment-settings", ADMIN, additional_instructions="x"),
                 503, "DEPENDENCY_UNAVAILABLE")
    finally:
        client.__exit__(None, None, None)
