"""HTTP test client of the API (contract 10.1 context locations) over a test world's services."""
import base64
import json

from fastapi.testclient import TestClient
from indexer.contract.common import Actor

from tests.support.ingestion import USER, context

ORIGIN = "https://testserver"
ACCESS_KEY = "k" * 32


class Api:
    def __init__(self, client: TestClient, csrf: str):
        self.client, self.csrf = client, csrf

    def headers(self, actor: Actor | None = None, **extra) -> dict[str, str]:
        headers = {"Origin": ORIGIN, "X-CSRF-Token": self.csrf, **extra}
        if actor is not None:
            text = json.dumps(context(actor).model_dump(mode="json"))
            headers["X-Request-Context"] = base64.b64encode(text.encode()).decode()
        return headers

    def get(self, path: str, actor: Actor | None = USER, **extra):
        return self.client.get(path, headers=self.headers(actor, **extra))

    def send(self, method: str, path: str, actor: Actor | None = USER, **body):
        if actor is not None:
            body = {"context": context(actor).model_dump(mode="json"), **body}
        return self.client.request(method, path, headers=self.headers(), json=body)

    def delete(self, path: str, actor: Actor = USER):
        return self.client.delete(path, headers=self.headers(actor))

    def upload(self, data: bytes, name: str = "a.docx", actor: Actor = USER, **fields):
        form = {"collection_id": "c1", "context": json.dumps(context(actor).model_dump(mode="json")), **fields}
        return self.client.post("/v1/ingest", headers=self.headers(), files={"file": (name, data)}, data=form)


def signed_in(app) -> tuple[TestClient, str]:
    client = TestClient(app, base_url=ORIGIN)
    client.__enter__()
    login = client.post("/v1/auth/login", headers={"Origin": ORIGIN}, json={"access_key": ACCESS_KEY})
    assert login.status_code == 200, login.text
    return client, login.json()["csrf_token"]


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


def sse(text: str) -> list[tuple[int, str, dict]]:
    events = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if line and not line.startswith(":"))
        if "event" in fields:
            events.append((int(fields["id"]), fields["event"], json.loads(fields["data"])))
    return events
