"""HTTP boundary (plan X-02, contract 0.4, 10.1, 10.5): the error registry, `X-Contract-Version`, the request
context view and the development-only context injection (plan D-01)."""
import ast
import json
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from indexer.config import Config
from indexer.contract.base import CONTRACT_VERSION
from indexer.contract.errors import ErrorCategory
from indexer.contracts import LEAF_CODES

from apps.api.errors import ERROR_REGISTRY, category_of, status_of
from apps.api.main import create_app
from tests.support.api import ACCESS_KEY, Api, error_of, signed_in
from tests.support.ingestion import ADMIN, USER, context, docx_bytes, memory_world

ROOT = Path(__file__).resolve().parents[1]
RAISERS = {"make_error", "ingestion_error", "model_error", "store_error", "tool_error", "fail", "IndexerError",
           "_error", "Error"}


def raised_codes():
    """String codes passed as the first argument (or `code=`) of the error constructors in the code base."""
    for path in [*(ROOT / "packages").rglob("*.py"), *(ROOT / "apps").rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name not in RAISERS:
                continue
            values = [node.args[0]] if node.args else []
            values += [keyword.value for keyword in node.keywords if keyword.arg == "code"]
            for value in values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value.isupper():
                    yield value.value, path.relative_to(ROOT)


def test_every_raised_code_is_registered():
    missing = sorted({f"{code} ({path})" for code, path in raised_codes() if code not in ERROR_REGISTRY})
    assert not missing, missing


def test_status_follows_the_category_with_the_kept_exceptions():
    from indexer.contract.errors import make_error

    expected = {ErrorCategory.INVALID_REQUEST: 422, ErrorCategory.NOT_FOUND: 404, ErrorCategory.UNSUPPORTED: 422,
                ErrorCategory.CONFLICT: 409, ErrorCategory.POLICY_DENIED: 403, ErrorCategory.LIMIT_EXCEEDED: 422,
                ErrorCategory.UNAVAILABLE: 503, ErrorCategory.TIMEOUT: 504, ErrorCategory.INTERNAL: 500}
    for category, status in expected.items():
        assert status_of(make_error("X_TEST", "m", category=category)) == status
    assert status_of(make_error("AUTH_REQUIRED", "m", category=ErrorCategory.POLICY_DENIED)) == 401
    assert status_of(make_error("UPLOAD_LIMIT", "m", category=ErrorCategory.LIMIT_EXCEEDED)) == 413
    assert status_of(make_error("DUPLICATE_DOCUMENT", "m", category=ErrorCategory.CONFLICT)) == 409


@pytest.fixture
def world(request):
    return memory_world(request)


@pytest.fixture
def api(world, tmp_path):
    app = create_app(Config(tmp_path / "data", access_key=ACCESS_KEY, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)
    client, csrf = signed_in(app)
    yield Api(client, csrf)
    client.__exit__(None, None, None)


def test_contract_version_header(api):
    response = api.get("/v1/context")
    assert response.headers["X-Contract-Version"] == CONTRACT_VERSION
    same_major = api.get("/v1/context", **{"X-Contract-Version": CONTRACT_VERSION.split(".")[0] + ".99.0"})
    assert same_major.status_code == 200
    other = api.get("/v1/context", **{"X-Contract-Version": "9.0.0"})
    error_of(other, 422, "UNSUPPORTED_CONTRACT_VERSION")


def test_context_view_reports_permissions(api):
    user = api.get("/v1/context", USER).json()
    assert user["actor"]["user_id"] == "u1" and user["permissions"] == ["document_search", "document_upload"]
    assert "document_approval" in api.get("/v1/context", ADMIN).json()["permissions"]
    assert user["development"] is False
    error_of(api.get("/v1/context", None), 422, "INVALID_REQUEST")  # no injection outside development


def test_upload_without_length_is_invalid_request(api):
    request = api.client.build_request("POST", "/v1/ingest", headers=api.headers(), content=b"x")
    del request.headers["content-length"]
    request.headers["transfer-encoding"] = "chunked"
    error_of(api.client.send(request), 422, "LENGTH_REQUIRED")


def development_app(tmp_path, world, **changes):
    dev = context(ADMIN).model_dump_json()
    config = Config(tmp_path / "data", web_dir=tmp_path / "no-web", dev_auth=True, dev_actor=dev, **changes)
    return create_app(config, ingestion=world.ingestion)


def test_development_context_is_injected_only_for_loopback_requests_without_context(tmp_path, world):
    app = development_app(tmp_path, world)
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        login = client.post("/v1/auth/login", headers={"Origin": "http://127.0.0.1:8000"}, json={})
        headers = {"Origin": "http://127.0.0.1:8000", "X-CSRF-Token": login.json()["csrf_token"]}
        injected = client.get("/v1/context", headers=headers).json()
        assert injected["actor"]["user_id"] == "admin" and injected["development"] is True
        upload = client.post("/v1/ingest", headers=headers, files={"file": ("a.docx", docx_bytes("본문"))},
                             data={"collection_id": "c1"})
        assert upload.status_code == 202, upload.text
        own = {"context": context(USER).model_dump(mode="json")}  # a sent context always wins
        explicit = client.post(f"/v1/documents/{upload.json()['document_id']}/pause", headers=headers, json=own)
        error_of(explicit, 404, "DOCUMENT_NOT_FOUND")
    with TestClient(app, base_url="http://indexer.example", client=("10.0.0.5", 50000)) as remote:
        error_of(remote.get("/v1/context", headers={"Authorization": "Bearer x"}), 401, "AUTH_REQUIRED")


def test_development_context_is_refused_outside_development(tmp_path, world):
    with pytest.raises(ValueError, match="INDEXER_DEV_ACTOR"):
        create_app(Config(tmp_path / "data", web_dir=tmp_path / "no-web", dev_actor=json.dumps({"actor": {}})),
                   ingestion=world.ingestion)


def test_a_code_raised_below_the_api_keeps_its_one_category():
    """Contract 1.8: one category per code, wherever its `Error` is built."""
    from indexer.agent.llm import AgentModelError, ModelCaller
    from indexer.ingestion.errors import refused_error

    # every code a leaf reader or parser raises as `IndexerError`
    for code in [*LEAF_CODES, "ARCHIVE_LIMIT", "ENCRYPTED_FILE", "INVALID_DOCUMENT", "INVALID_REQUEST",
                 "CAPABILITY_UNAVAILABLE"]:
        assert refused_error(code, "m", retryable=False).category == category_of(code), code
    for body in ({}, {"choices": [{"message": {"content": 1}}]}):
        with pytest.raises(AgentModelError) as error:
            ModelCaller._content(body)
        assert error.value.error.category == category_of("LLM_INVALID_RESPONSE")


@pytest.mark.parametrize(("failure", "status", "code"), [
    (psycopg.OperationalError("lost"), 503, "DEPENDENCY_UNAVAILABLE"), (KeyError("a bug"), 500, "INTERNAL_ERROR")])
def test_1_8_an_unhandled_api_failure_says_what_failed(tmp_path, world, failure, status, code):
    app = create_app(Config(tmp_path / "data", access_key=ACCESS_KEY, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)

    @app.get("/probe-failure")
    def probe():
        raise failure

    with TestClient(app) as client:
        error_of(client.get("/probe-failure"), status, code)
