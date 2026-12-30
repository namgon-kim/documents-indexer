"""Agent worlds: ingestion and search over memory or PostgreSQL stores (`tests.support.search`) plus the run
service with a deterministic fake LLM behind the real model gateway (mock HTTP transport; no provider is reached).

`FakeLLM` answers `/chat/completions` by the task marker that starts each system prompt (`[goal_analysis]`,
`[assist]`, `[answer_generation]`, `[answer_revision]`); tests replace its behaviours per case.
"""
import dataclasses
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from indexer.agent.assembly import assemble_agent
from indexer.agent.settings import AgentSettings
from indexer.contract.model_refs import TaskType

from tests.support.ingestion import ADMIN, context
from tests.support.models import model, provider, put_task_default
from tests.support.search import search_world


def goal(statement: str, goal_type: str = "lookup", ref: str = "g1", **fields) -> dict:
    return {"ref": ref, "parent": None, "goal_type": goal_type, "required": True, "statement": statement,
            "conditions": [], "depends_on": [], "search_terms": [fields.pop("terms", statement)], **fields}


def keyword_stance(requirement: str, text: str) -> str:
    words = [word for word in re.findall(r"[^\W_]{2,}", requirement)]
    return "supports" if any(word in text for word in words) else "irrelevant"


def first_sentence(text: str) -> str:
    """The longest line of the evidence text (search excerpts start with the heading path), first sentence."""
    line = max((line.strip() for line in text.splitlines() if line.strip()), key=len, default="")
    sentence = re.split(r"(?<=[.!?。])\s", line)[0]
    return sentence.strip().rstrip(".") + "."


def cite_each(user: dict) -> str:
    """Cites the first sentence of each evidence; the entailment call (payload `claims`) finds every claim
    entailed."""
    if "claims" in user:
        return "\n".join(f"{claim['id']}: entailed" for claim in user["claims"])
    return "\n".join(f"{first_sentence(item['text'])}[{item['n']}]" for item in user["evidence"])


@dataclass
class FakeLLM:
    analysis: Callable[[dict], dict] | dict = field(default_factory=lambda: {"goals": [goal("질문")]})
    stance: Callable[[str, str], str] = keyword_stance
    proposals: Callable[[dict], list[dict]] = lambda user: []
    terms: Callable[[dict], list[str]] = lambda user: []
    answer: Callable[[dict], str] = cite_each
    revise: Callable[[dict], str] | None = None
    fail: set[str] = field(default_factory=set)  # task markers that answer with an invalid body
    calls: list[tuple[str, dict]] = field(default_factory=list)
    on_call: Callable[[str, dict], None] | None = None

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.calls]

    def _assist(self, user: dict) -> dict:
        requirements = {item["requirement_id"]: item["statement"] for item in user["requirements"]}
        judgments = [{"evidence_id": item["evidence_id"], "requirement_id": requirement_id,
                      "stance": self.stance(requirements[requirement_id], item["text"]), "reason": "fake"}
                     for item in user["candidates"] for requirement_id in item["judge_for"]]
        return {"judgments": judgments, "proposed_actions": self.proposals(user),
                "proposed_requirements": [], "proposed_terms": self.terms(user)}

    def __call__(self, request) -> tuple[int, dict]:
        data = json.loads(request.content)
        system, user = data["messages"][0]["content"], json.loads(data["messages"][1]["content"])
        kind = system[1:system.index("]")]
        self.calls.append((kind, user))
        if self.on_call is not None:
            self.on_call(kind, user)
        if kind in self.fail:
            return 500, {"error": "down"}
        if kind == "goal_analysis":
            content: Any = self.analysis(user) if callable(self.analysis) else self.analysis
        elif kind == "assist":
            content = self._assist(user)
        elif kind == "answer_revision":
            content = (self.revise or self.answer)(user)
        else:
            content = self.answer(user)
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        return 200, {"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                     "usage": {"total_tokens": 10}}


def register_llms(models) -> None:
    models.service.put_provider(provider("llm", data_location="local"), credential=None)
    models.service.put_model(model("reason-1", "llm", "llm", capabilities=["text_generation", "structured_output"]))
    models.service.put_model(model("answer-1", "llm", "llm", capabilities=["text_generation"]))
    put_task_default(models.service, TaskType.AGENT_REASONING, "reason-1", [], ADMIN, None)
    put_task_default(models.service, TaskType.ANSWER_GENERATION, "answer-1", [], ADMIN, None)


def agent_world(request, backend: str = "memory", *, settings: AgentSettings | None = None):
    world = search_world(request, backend)
    llm = FakeLLM()
    world.models.http.handlers["/chat/completions"] = llm
    register_llms(world.models)
    runtime = world.ingestion.runtime
    world.agent = assemble_agent(runtime.stores, world.ingestion.search, runtime.security, runtime.gateway,
                                 settings=settings or AgentSettings(), clock=world.clock.now)
    world.llm = llm
    return world


def ask(world, question: str, actor=None, **options):
    """Create a run and execute it inline; returns the finished run."""
    ctx = context(actor) if actor else context()
    run = world.agent.create_run(ctx, question, **options)
    return world.agent.execute(run.run_id, "test-runtime")


def stored_answer(world, run_id: str) -> dict | None:
    return world.agent.runs.get_answer(run_id)


def ledger(world, run_id: str) -> dict:
    return world.agent.runs.get_ledger(run_id)


def sql_proposal(user: dict, sql: str, *, interpretation: str = "질문의 조건을 그대로 적용한 질의") -> list[dict]:
    """The `query` proposal of the request's open structured-query check: SQL over the first table card (`tables`,
    design table-datasets §7.4), aliased `t1`."""
    checks = [item for item in user["open_checks"] if item["check_type"] == "structured_query"]
    cards = user.get("tables") or []
    if not checks or not cards:
        return []
    return [{"check_id": checks[0]["check_id"], "tool": "query", "input": {
        "tables": [{"alias": "t1", "target": cards[0]["element_ref"]}], "sql": sql,
        "interpretation": interpretation}}]


def move_out_of_scope(world, document_id) -> None:
    """The document's current collection is one no requester of the tests is allowed (4.9 judgment 2), as after it
    was moved: it stays published, and only access to it is lost."""
    store = world.agent.deps.documents
    original = store.get_document

    def get_document(wanted):
        record = original(wanted)
        if record is not None and wanted == document_id:
            moved = record.document.model_copy(update={"collection_id": "elsewhere"})
            return dataclasses.replace(record, document=moved)
        return record

    store.get_document = get_document

