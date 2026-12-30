"""HTTP API over the ingestion services (contract 10.1, 10.2, 10.5) on memory and PostgreSQL stores, with the fake
assessor and parser of `tests.support.ingestion` (no provider is reached)."""
import base64
import io
import json
import zipfile
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from indexer.config import Config
from indexer.contract.common import Actor

from apps.api.main import create_app
from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, OTHER, USER, context, docx_bytes, memory_world, postgres_world
from tests.support.stores import change_events

world = implementations(memory=memory_world, postgres=postgres_world)
MANAGER = Actor(actor_type="user", user_id="m1", role="manager")
ORIGIN = "https://testserver"
ACCESS_KEY = "k" * 32


class Api:
    def __init__(self, client: TestClient, csrf: str):
        self.client, self.csrf = client, csrf

    def _headers(self, actor: Actor | None = None) -> dict[str, str]:
        headers = {"Origin": ORIGIN, "X-CSRF-Token": self.csrf}
        if actor is not None:
            text = json.dumps(context(actor).model_dump(mode="json"))
            headers["X-Request-Context"] = base64.b64encode(text.encode()).decode()
        return headers

    def upload(self, data: bytes, name: str = "a.docx", actor: Actor | None = USER, **fields):
        form = {"collection_id": "c1", **fields}
        form = {key: value for key, value in form.items() if value is not None}  # None leaves the part out
        if actor is not None:
            form["context"] = json.dumps(context(actor).model_dump(mode="json"))
        return self.client.post("/v1/ingest", headers=self._headers(), files={"file": (name, data)}, data=form)

    def processing(self, document_id: str, actor: Actor = USER):
        return self.client.get(f"/v1/documents/{document_id}/processing", headers=self._headers(actor))

    def control(self, document_id: str, action: str, actor: Actor = USER):
        body = {"context": context(actor).model_dump(mode="json"), "reason": "test"}
        return self.client.post(f"/v1/documents/{document_id}/{action}", headers=self._headers(), json=body)

    def delete(self, document_id: str, actor: Actor = USER):
        return self.client.delete(f"/v1/ingest/{document_id}", headers=self._headers(actor))

    def source(self, document_id: str, actor: Actor = USER):
        return self.client.get(f"/v1/ingest/{document_id}/source", headers=self._headers(actor))


@pytest.fixture
def api(world, tmp_path):
    app = create_app(Config(tmp_path / "data", access_key=ACCESS_KEY, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)
    with TestClient(app, base_url=ORIGIN) as client:
        login = client.post("/v1/auth/login", headers={"Origin": ORIGIN}, json={"access_key": ACCESS_KEY})
        assert login.status_code == 200
        yield Api(client, login.json()["csrf_token"])


def error_of(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code and error["request_id"] == response.headers["X-Request-ID"]
    assert {"message", "category", "retryable"} <= error.keys()
    return error


def without_request_id(response) -> dict:
    body = response.json()
    body["error"].pop("request_id")
    return body


def test_upload_with_context_registers_and_shows_processing(api, world):
    response = api.upload(docx_bytes("일반 본문입니다."), tags=json.dumps(["계약"]),
                          document_policy=json.dumps({"external_transfer": "denied"}))
    assert response.status_code == 202, response.text
    body = response.json()
    document_id = body["document_id"]
    assert body["format"] == "docx" and body["size_bytes"] > 0 and len(body["sha256"]) == 64
    assert body["processing"]["phase"] == "uploaded" and body["processing"]["document_id"] == document_id
    record = world.stores.documents.get_document(document_id)
    assert record.document.tags == ["계약"] and record.document.data_policy.external_transfer == "denied"
    assert api.processing(document_id).json()["phase"] == "uploaded"
    world.run()
    view = api.processing(document_id).json()
    assert view["phase"] == "basic_published" and view["searchable"] and view["approval_state"] == "not_required"


def test_omitted_collection_is_the_single_allowed_one_and_outside_is_invalid(api, world):
    response = api.upload(docx_bytes("컬렉션 생략"), collection_id=None)  # the context allows only `c1` (D-10)
    assert response.status_code == 202, response.text
    assert world.stores.documents.get_document(response.json()["document_id"]).document.collection_id == "c1"
    error_of(api.upload(docx_bytes("다른 컬렉션"), collection_id="c9"), 422, "INVALID_REQUEST")


def test_missing_or_invalid_context_is_invalid_request(api):
    data = docx_bytes("본문")
    error = error_of(api.upload(data, actor=None), 422, "INVALID_REQUEST")
    assert error["category"] == "invalid_request"
    error_of(api.upload(data, actor=None, context="{not json"), 422, "INVALID_REQUEST")
    error_of(api.upload(data, actor=None, context=json.dumps({"access_scope": {}})), 422, "INVALID_REQUEST")
    error_of(api.upload(data, tags="not json"), 422, "INVALID_REQUEST")
    document_id = api.upload(data).json()["document_id"]
    no_header = api.client.get(f"/v1/documents/{document_id}/processing")
    error_of(no_header, 422, "INVALID_REQUEST")
    in_query = api.client.get(f"/v1/documents/{document_id}/processing?context=x", headers=api._headers(USER))
    error_of(in_query, 422, "INVALID_REQUEST")


def test_requests_need_a_session(api):
    api.client.cookies.clear()
    error_of(api.client.get(f"/v1/documents/{uuid4()}/processing", headers=api._headers(USER)),
             401, "AUTH_REQUIRED")
    error_of(api.upload(docx_bytes("본문")), 401, "AUTH_REQUIRED")


def test_upload_needs_length_and_respects_the_limit(api, world):
    over = world.ingestion.runtime.settings.max_upload_bytes + 70000
    response = api.client.post("/v1/ingest", headers={**api._headers(), "Content-Length": str(over)},
                               content=b"")
    error = error_of(response, 413, "UPLOAD_LIMIT")
    assert error["category"] == "limit_exceeded"


def test_inaccessible_and_missing_documents_are_the_same_not_found(api, world):
    document_id = api.upload(docx_bytes("본문")).json()["document_id"]
    hidden = api.processing(document_id, OTHER)
    missing = api.processing(str(uuid4()), OTHER)
    assert "details" not in error_of(hidden, 404, "DOCUMENT_NOT_FOUND")  # 1.8: nothing about the target
    assert without_request_id(hidden) == without_request_id(missing)
    for action in ("pause", "cancel"):
        refused = api.control(document_id, action, OTHER)
        error_of(refused, 404, "DOCUMENT_NOT_FOUND")
        assert without_request_id(refused) == without_request_id(missing)
    assert without_request_id(api.source(document_id, OTHER)) == without_request_id(missing)
    assert api.processing(document_id, ADMIN).status_code == 200  # document_approval sees the status


def test_pause_resume_and_retry_follow_the_accepting_states(api, world):
    document_id = api.upload(docx_bytes("본문")).json()["document_id"]
    paused = api.control(document_id, "pause")
    assert paused.status_code == 200 and paused.json()["paused"] is True
    error_of(api.control(document_id, "retry"), 409, "CONTROL_NOT_ALLOWED")
    assert world.run() == 0  # nothing leased while paused
    resumed = api.control(document_id, "resume")
    assert resumed.status_code == 200 and resumed.json()["paused"] is False
    error_of(api.control(document_id, "resume"), 409, "CONTROL_NOT_ALLOWED")
    world.run()
    assert api.processing(document_id).json()["phase"] == "basic_published"

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "not xml")
    broken = api.upload(buffer.getvalue(), name="broken.docx").json()["document_id"]
    world.run()
    assert api.processing(broken).json()["phase"] == "failed"
    retried = api.control(broken, "retry")
    assert retried.status_code == 200 and retried.json()["phase"] == "inspecting"


def test_pending_approval_accepts_only_cancel(api, world):
    document_id = api.upload(docx_bytes("기밀 계약 조건")).json()["document_id"]
    world.run()
    view = api.processing(document_id).json()
    assert view["phase"] == "assessing_security" and view["approval_state"] == "pending"
    for action in ("pause", "resume", "retry"):
        error_of(api.control(document_id, action), 409, "SECURITY_APPROVAL_REQUIRED")
    cancelled = api.control(document_id, "cancel")
    assert cancelled.status_code == 202 and cancelled.json() == {"document_id": document_id, "accepted": True}
    error_of(api.processing(document_id), 404, "DOCUMENT_NOT_FOUND")
    events = change_events(world.stores.documents, document_id)
    assert [(event.action, event.accepted) for event in events] == [
        ("pause", False), ("resume", False), ("retry", False), ("cancel", True)]


def test_source_is_provided_to_owner_and_managers_only(api, world):
    data = docx_bytes("기밀 계약 조건")
    document_id = api.upload(data, name="계약서.docx").json()["document_id"]
    world.run()  # waits for approval: the uploader and managers still get the source (4.9)
    owner = api.source(document_id)
    assert owner.status_code == 200 and owner.content == data
    assert owner.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    assert "filename*=UTF-8''%EA%B3%84%EC%95%BD%EC%84%9C.docx" in owner.headers["content-disposition"]
    assert api.source(document_id, MANAGER).content == data
    error_of(api.source(document_id, OTHER), 404, "DOCUMENT_NOT_FOUND")


def test_delete_is_cancel(api, world):
    data = docx_bytes("본문")
    document_id = api.upload(data).json()["document_id"]
    world.run()
    deleted = api.delete(document_id)
    assert deleted.status_code == 202 and deleted.json() == {"document_id": document_id, "accepted": True}
    error_of(api.processing(document_id), 404, "DOCUMENT_NOT_FOUND")
    error_of(api.source(document_id), 404, "DOCUMENT_NOT_FOUND")
    error_of(api.delete(document_id), 404, "DOCUMENT_NOT_FOUND")
    world.run()
    assert world.phase(document_id) == "deleted"
    again = api.upload(data)  # a deleted document is no duplicate (3.14)
    assert again.status_code == 202


def test_duplicate_upload_keeps_the_existing_status_code(api):
    data = docx_bytes("같은 파일")
    api.upload(data)
    error = error_of(api.upload(data), 409, "DUPLICATE_DOCUMENT")
    assert error["category"] == "conflict" and "document_ids" in error["details"]
    assert api.upload(data, allow_duplicate="true").status_code == 202


def test_health_and_app_without_injected_ingestion(tmp_path):
    app = create_app(Config(tmp_path / "data", web_dir=tmp_path / "no-web"))
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.json() == {"status": "ok", "stores": "memory"}
    assert response.headers["X-Request-ID"]
