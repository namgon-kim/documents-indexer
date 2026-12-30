"""Question-run endpoints (contract 10.2, 10.3, 10.5, 9.3, 9.5) over the run service on memory and PostgreSQL
stores with the fake LLM (no provider is reached)."""
import base64
import json
import logging

import pytest
from fastapi.testclient import TestClient
from indexer.config import Config
from indexer.observability import ContextFilter

from apps.api.main import create_app
from tests.support.agent import agent_world, goal
from tests.support.contract_suite import implementations
from tests.support.ingestion import OTHER, USER, context, docx_bytes

world = implementations(memory=lambda request: agent_world(request, "memory"),
                        postgres=lambda request: agent_world(request, "postgres"))
ORIGIN = "https://testserver"
ACCESS_KEY = "k" * 32
BUDGET = "2024년 교육혁신 사업 예산은 1,200원이다."


class Api:
    def __init__(self, client: TestClient, csrf: str):
        self.client, self.csrf = client, csrf

    def headers(self, actor=None) -> dict[str, str]:
        headers = {"Origin": ORIGIN, "X-CSRF-Token": self.csrf}
        if actor is not None:
            text = json.dumps(context(actor).model_dump(mode="json"))
            headers["X-Request-Context"] = base64.b64encode(text.encode()).decode()
        return headers

    def ask(self, question: str, actor=USER, **fields):
        body = {"context": context(actor).model_dump(mode="json"), "question": question, **fields}
        return self.client.post("/v1/runs", headers=self.headers(), json=body)

    def get(self, path: str, actor=USER, **headers):
        return self.client.get(path, headers=self.headers(actor) | headers)

    def cancel(self, run_id: str, actor=USER):
        return self.client.post(f"/v1/runs/{run_id}/cancel", headers=self.headers(),
                                json={"context": context(actor).model_dump(mode="json")})


def make_api(world, tmp_path, *, inline: bool):
    app = create_app(Config(tmp_path / "data", access_key=ACCESS_KEY, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion, agent=world.agent, inline_runs=inline)
    client = TestClient(app, base_url=ORIGIN)
    client.__enter__()
    login = client.post("/v1/auth/login", headers={"Origin": ORIGIN}, json={"access_key": ACCESS_KEY})
    assert login.status_code == 200
    return Api(client, login.json()["csrf_token"]), client


@pytest.fixture
def api(world, tmp_path):
    api, client = make_api(world, tmp_path, inline=True)
    yield api
    client.__exit__(None, None, None)


def publish(world, *paragraphs, **options) -> str:
    document_id = world.upload(docx_bytes(*paragraphs), **options).document_id
    world.run()
    return document_id


def error_of(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code and error["request_id"] == response.headers["X-Request-ID"]
    return error


def test_a_waited_run_returns_its_answer_and_the_history_shows_it_again(api, world):
    document_id = publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산")]}
    response = api.ask("교육혁신 사업 예산은?", wait=True, conversation_id="conv-api")
    assert response.status_code == 200, response.text
    body = response.json()
    run, answer = body["run"], body["answer"]
    assert set(run) == {"run_id", "status", "stop_reason", "started_at", "finished_at"}
    assert run["status"] == "completed" and answer["answer_status"] == "answered"
    assert "dependency_document_ids" not in answer["claims"][0]  # internal references stay inside (9.4)
    again = api.get(f"/v1/runs/{run['run_id']}").json()
    assert again["answer"] == answer and again["run"] == run
    conversation = api.get("/v1/conversations/conv-api").json()
    [turn] = conversation["turns"]["items"]
    assert turn["turn"]["question"] == "교육혁신 사업 예산은?" and turn["answer"]["body"] == answer["body"]
    citation = api.get(f"/v1/citations/{run['run_id']}/1")
    assert citation.status_code == 200 and citation.json()["latest"] is None
    assert citation.json()["citation"]["evidence_ref"]["document_ids"] == [document_id]
    # 9.3: another requester who cannot access the document, and a number that does not exist, look the same.
    hidden, missing = api.get(f"/v1/citations/{run['run_id']}/1", OTHER), api.get(f"/v1/citations/{run['run_id']}/9")
    for item in (hidden, missing):
        error = error_of(item, 404, "EVIDENCE_NOT_FOUND")
        assert "details" not in error
    assert api.get(f"/v1/runs/{run['run_id']}", OTHER).json()["answer"] is None  # 9.5 for the other requester


@pytest.mark.parametrize("wait", [False, True])  # after the response, or before it
def test_the_log_records_of_a_run_the_api_executes_carry_its_run_id(api, world, caplog, wait):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산")]}
    caplog.set_level(logging.INFO, logger="indexer")
    caplog.handler.addFilter(ContextFilter())
    response = api.ask("교육혁신 사업 예산은?", wait=wait)
    run_id = response.json()["run"]["run_id"] if wait else response.json()["run_id"]
    executed = [record for record in caplog.records if record.name.startswith("indexer.agent")]
    assert executed and {(record.run_id, record.request_id) for record in executed} == {
        (run_id, response.headers["X-Request-ID"])}


def test_a_run_without_wait_is_accepted_and_its_events_stream_in_order(api, world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산")]}
    accepted = api.ask("교육혁신 사업 예산은?")
    assert accepted.status_code == 202 and set(accepted.json()) == {"run_id"}
    run_id = accepted.json()["run_id"]
    assert api.get(f"/v1/runs/{run_id}").json()["run"]["status"] == "completed"  # inline runner finished it
    stream = api.get(f"/v1/runs/{run_id}/events")
    assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
    events = [block for block in stream.text.split("\n\n") if block.strip()]
    ids = [int(block.split("\n")[0][len("id: "):]) for block in events]
    names = [block.split("\n")[1][len("event: "):] for block in events]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    assert names[-2:] == ["run.status", "answer.completed"] and "run.action" in names
    assert "answer.delta" not in names
    # An action names what it checks, so the screen can say it in words: the check types and the question's terms.
    actions = [json.loads(block.split("\n")[2][len("data: "):]) for block, name in zip(events, names) if name == "run.action"]
    searches = [data for data in actions if data["tool"] == "search"]
    assert searches and all(data["check_types"] for data in actions)
    assert "ranked_search" in searches[0]["check_types"] and searches[0]["terms"] == ["교육혁신 사업 예산"]
    resumed = api.get(f"/v1/runs/{run_id}/events", **{"Last-Event-ID": str(ids[-2])})
    assert [block.split("\n")[1] for block in resumed.text.split("\n\n") if block.strip()] == [
        "event: answer.completed"]


def test_run_errors_follow_the_contract(api, world):
    error_of(api.get("/v1/runs/no-such-run"), 404, "RUN_NOT_FOUND")
    error_of(api.cancel("no-such-run"), 404, "RUN_NOT_FOUND")
    world.llm.analysis = {"goals": [goal("x")]}
    run_id = api.ask("질문", wait=True).json()["run"]["run_id"]
    error_of(api.cancel(run_id), 409, "RUN_ALREADY_FINISHED")
    response = api.client.post("/v1/runs", headers=api.headers(), json={"question": "질문"})
    error_of(response, 422, "INVALID_REQUEST")  # no context
    response = api.ask("x" * 2001)
    error_of(response, 422, "INVALID_REQUEST")


def test_a_queued_run_without_a_worker_is_cancelled_by_the_request(world, tmp_path):
    api, client = make_api(world, tmp_path, inline=False)
    try:
        accepted = api.ask("질문")
        run_id = accepted.json()["run_id"]
        assert api.get(f"/v1/runs/{run_id}").json()["run"]["status"] == "queued"
        cancelled = api.cancel(run_id)
        assert cancelled.status_code == 200
        assert cancelled.json() == {"run": {**cancelled.json()["run"], "status": "cancelled",
                                            "stop_reason": "cancelled"}, "answer": None}
        assert world.llm.calls == []  # nothing ran
    finally:
        client.__exit__(None, None, None)
