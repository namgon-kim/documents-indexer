"""Plan F-05 내용 1: contract 10.1 RequestContext reception through one FastAPI dependency."""
import base64
import json
from typing import Annotated

import pytest
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from apps.api.request_context import RequestContextDep, RequestContextError

CONTEXT = {
    "actor": {"actor_type": "user", "user_id": "u1", "role": "user"},
    "access_scope": {"access_tags": ["team"], "scope_version": "s1"},
    "data_policy": {"external_transfer": "allowed", "policy_version": "p1"},
}


def encoded(value) -> str:
    return base64.b64encode(json.dumps(value).encode()).decode()


@pytest.fixture(scope="module")
def client():
    app = FastAPI()

    @app.exception_handler(RequestContextError)
    async def handle(request: Request, error: RequestContextError):
        return JSONResponse({"error": {**error.error.to_contract(), "request_id": "r"}}, status_code=error.status)

    @app.get("/items")
    @app.delete("/items")
    @app.post("/items")
    async def items(context: RequestContextDep):
        return {"user_id": context.actor.user_id, "role": context.actor.role}

    @app.post("/upload")
    async def upload(context: RequestContextDep, file: Annotated[UploadFile, File()]):
        return {"user_id": context.actor.user_id, "size": len(await file.read())}

    return TestClient(app)


def assert_invalid(response):
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "INVALID_REQUEST" and error["category"] == "invalid_request"
    assert error["retryable"] is False and "details" not in error
    assert "u1" not in error["message"]


def test_header_for_body_less_requests(client):
    for method in ("get", "delete", "post"):
        response = client.request(method, "/items", headers={"X-Request-Context": encoded(CONTEXT)})
        assert response.status_code == 200 and response.json() == {"user_id": "u1", "role": "user"}


def test_json_body_context(client):
    response = client.post("/items", json={"context": CONTEXT, "question": "q"})
    assert response.status_code == 200 and response.json()["user_id"] == "u1"


def test_multipart_context_part(client):
    response = client.post("/upload", data={"context": json.dumps(CONTEXT)}, files={"file": ("a.txt", b"abc")})
    assert response.status_code == 200 and response.json() == {"user_id": "u1", "size": 3}


@pytest.mark.parametrize("kwargs", [
    {},  # missing everywhere
    {"headers": {"X-Request-Context": "not base64!"}},
    {"headers": {"X-Request-Context": base64.b64encode(b"{oops").decode()}},
    {"headers": {"X-Request-Context": encoded(["list"])}},
    {"headers": {"X-Request-Context": encoded({**CONTEXT, "actor": None})}},
    {"headers": {"X-Request-Context": encoded({k: v for k, v in CONTEXT.items() if k != "actor"})}},
    {"headers": {"X-Request-Context": encoded({**CONTEXT, "actor": {**CONTEXT["actor"], "role": "owner"}})}},
    {"headers": {"X-Request-Context": encoded({**CONTEXT, "actor": {"actor_type": "system",
                                                                    "system_component": "x"}})}},
    {"headers": {"X-Request-Context": encoded({**CONTEXT, "access_scope": {"scope_version": "s1"}})}},
    {"headers": [("X-Request-Context", encoded(CONTEXT)), ("X-Request-Context", encoded(CONTEXT))]},
])
def test_invalid_header_context(client, kwargs):
    assert_invalid(client.get("/items", **kwargs))


def test_query_string_is_forbidden(client):
    assert_invalid(client.get("/items", params={"context": encoded(CONTEXT)},
                              headers={"X-Request-Context": encoded(CONTEXT)}))
    assert_invalid(client.get("/items", params={"X-Request-Context": encoded(CONTEXT)}))


def test_body_and_header_together_are_rejected(client):
    header = {"X-Request-Context": encoded(CONTEXT)}
    assert_invalid(client.post("/items", json={"context": CONTEXT}, headers=header))
    assert_invalid(client.post("/items", json={"question": "q"}, headers=header))
    assert_invalid(client.post("/upload", data={"context": json.dumps(CONTEXT)}, files={"file": ("a", b"x")},
                               headers=header))


@pytest.mark.parametrize("body", [{"question": "q"}, {"context": None}, {"context": {**CONTEXT, "actor": None}},
                                  ["context"]])
def test_invalid_json_body_context(client, body):
    assert_invalid(client.post("/items", json=body))


def test_invalid_multipart_context(client):
    assert_invalid(client.post("/upload", files={"file": ("a", b"x")}))
    assert_invalid(client.post("/upload", data={"context": "{oops"}, files={"file": ("a", b"x")}))
    assert_invalid(client.post("/upload", files=[("context", (None, json.dumps(CONTEXT))),
                                                 ("context", (None, json.dumps(CONTEXT))), ("file", ("a", b"x"))]))
    assert_invalid(client.post("/upload", files={"context": ("c.json", json.dumps(CONTEXT).encode()),
                                                 "file": ("a", b"x")}))
