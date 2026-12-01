"""Review findings of the question runtime (contract 4.4, 7.6, 8.2, 9.4, 9.5; plan A-01, A-07, A-08, A-11):
each test reproduces one finding over the real stores and tools with the fake LLM of `tests.support.agent`."""
import dataclasses
import json
from datetime import UTC, datetime

import pytest
from indexer.agent.answer import verify_text
from indexer.agent.ledger import Ledger
from indexer.agent.redaction import redact
from indexer.agent.settings import AgentSettings, default_limits
from indexer.contract.agent import CheckParameters, GoalType, Stance
from indexer.contract.answer import Answer, ClaimSupport
from indexer.contract.enums import CheckType
from indexer.contract.errors import make_error
from indexer.contract.tools import PerformedScope, ToolOutcome, ToolResult
from indexer.contract.values import Continuation
from indexer.tools import Executed
from indexer.tools.common import make_evidence

from tests.support.agent import agent_world, ask, goal, ledger, stored_answer
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import context, docx_bytes

BUDGET = "2024년 교육혁신 사업 예산은 1,200원이다."


@pytest.fixture
def world(request):
    return agent_world(request, "memory")


def publish(world, *paragraphs, name="a.docx", **options) -> str:
    document_id = world.upload(docx_bytes(*paragraphs), name=name, **options).document_id
    world.run()
    return document_id


def checks(data: dict) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for check in data["checks"]:
        found.setdefault(check["check_type"], []).append(check["state"])
    return found


def query_plan(user, **fields):
    [check] = [item for item in user["open_checks"] if item["check_type"] == "structured_query"]
    table = next(item for item in user["candidates"] + user["known_evidence"] if "element_ref" in item)
    return [{"check_id": check["check_id"], "tool": "query", "input": {
        "target": table["element_ref"], "operation": "sum", "column": {"column_name": "금액(원)"}, **fields}}]


def proposals(**fields):
    return lambda user: query_plan(user, **fields) if any(
        item["check_type"] == "structured_query" for item in user["open_checks"]) else []


def evidence_ref(document_id="d1", text="", kind="element"):
    fields = {"element_ref": {"document_id": document_id, "generation": 1, "element_id": f"el_{abs(hash(text))}",
                              "element_type": "text"}}
    return make_evidence(kind=kind, document_ids=[document_id], snapshot_id="s1",
                         source_locations=[{"document_id": document_id, "source_unit_id": "u1",
                                            "unit_kind": "page", "page_number": 1}],
                         excerpt=text, values=[], provenance={"origin": "source", "confidence": None},
                         quality_status="accepted", **fields)


def judged(*texts):
    ledger = Ledger.empty("r1", "s1")
    goal_ = ledger.add_goal(parent=None, goal_type=GoalType.LOOKUP, required=True, statement="질문", conditions=[],
                            depends_on=[], change="registered")
    requirement = ledger.add_requirement(goal_.goal_id, "질문", "standard")
    ledger.add_check(requirement.requirement_id, CheckType.RANKED_SEARCH, CheckParameters(terms=["질문"]))
    mapping = {}
    for number, text in enumerate(texts, 1):
        item, _ = ledger.add_evidence(evidence_ref(f"d{number}", text), "T1")
        ledger.assess(item.evidence_id, requirement.requirement_id, Stance.SUPPORTS, "model")
        mapping[number] = item.evidence_id
    return ledger, mapping


def supports(ledger, mapping, text):
    return [item.support for item in verify_text(text, mapping, ledger, set(ledger.evidence)).verified]


# --- R03: query results keep their group keys for the ledger and the answer input -----------------------------


def test_r03_group_keys_of_a_query_result_reach_the_answer_and_bind_the_claimed_values(world):
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    world.llm.analysis = {"goals": [goal("부서별 금액 합계", "aggregation", terms="예산 금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "supports"
    world.llm.proposals = proposals(group_by={"column_name": "부서"})
    seen = []

    def answer(user):
        seen.append(user)
        [item] = [item for item in user["evidence"] if item["kind"] == "query_result"]
        return f"개발 부서의 금액 합계는 150원이다.[{item['n']}]\n영업 부서의 금액 합계는 150원이다.[{item['n']}]"

    world.llm.answer = answer
    run = ask(world, "부서별 예산 금액 합계는?")
    [result] = [item for item in seen[0]["evidence"] if item["kind"] == "query_result"]
    assert "영업" in json.dumps(result, ensure_ascii=False) and "개발" in json.dumps(result, ensure_ascii=False)
    claims = stored_answer(world, run.run_id)["claims"]
    assert [claim["text"] for claim in claims] == ["영업 부서의 금액 합계는 150원이다.[1]"]


# --- R04: values, units and targets of a claim are bound to the cited evidence ---------------------------------


def test_r04_claim_numbers_are_bound_to_their_unit_target_and_polarity():
    ledger, mapping = judged("A팀 100명, B팀 200명이 참여했다.")
    assert supports(ledger, mapping, "A팀은 100명이 참여했다.[1]\nB팀은 200명이 참여했다.[1]\nA팀은 200명이 참여했다.[1]") == [
        ClaimSupport.SUPPORTED, ClaimSupport.SUPPORTED, ClaimSupport.UNSUPPORTED]
    ledger, mapping = judged("A팀 인원은 100명이다.")
    assert supports(ledger, mapping, "A팀 예산은 100만원이다.[1]") == [ClaimSupport.UNSUPPORTED]
    ledger, mapping = judged("매출은 100억원, 영업이익은 20억원이다.")
    assert supports(ledger, mapping, "영업이익은 100억원이다.[1]\n영업이익은 20억원이다.[1]") == [
        ClaimSupport.UNSUPPORTED, ClaimSupport.SUPPORTED]
    ledger, mapping = judged("매출은 100억원이다.")
    assert supports(ledger, mapping, "영업이익은 100억원이다.[1]") == [ClaimSupport.UNVERIFIABLE]
    ledger, mapping = judged("가 사업은 승인되지 않았다.")
    assert supports(ledger, mapping, "가 사업은 승인되었다.[1]\n가 사업은 승인되지 않았다.[1]") == [
        ClaimSupport.UNVERIFIABLE, ClaimSupport.SUPPORTED]
    ledger, mapping = judged("2023년 사업 예산은 900원이다. 2024년 사업 예산은 1,200원이다.")
    assert supports(ledger, mapping, "2024년 사업 예산은 1,200원이다.[1]\n2024년 사업 예산은 900원이다.[1]") == [
        ClaimSupport.SUPPORTED, ClaimSupport.UNSUPPORTED]


# --- R05: a structured result supports a requirement by code only when its plan matches the goal --------------


def test_r05_a_query_missing_the_goal_condition_is_not_supporting_by_code(world):
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    conditions = [{"kind": "value", "value": "개발", "origin": "user_explicit"}]
    world.llm.analysis = {"goals": [goal("개발 부서 금액 합계", "aggregation", terms="예산 금액", structured=True,
                                         conditions=conditions)]}
    world.llm.stance = lambda requirement, text: "irrelevant"  # the model judges only what code cannot
    world.llm.proposals = proposals()  # no filter on 부서
    run = ask(world, "개발 부서 예산 금액 합계는?")
    data = ledger(world, run.run_id)
    result = next(item for item in data["evidence"] if item["evidence_ref"]["kind"] == "query_result")
    assert [entry["judged_by"] for entry in result["assessments"]] in ([], ["model"])
    assert data["requirements"][0]["status"] != "satisfied"
    assert stored_answer(world, run.run_id)["answer_status"] != "answered"

    world.llm.proposals = proposals(filters=[{"column": {"column_name": "부서"}, "operator": "eq", "value": {
        "raw": "개발", "value": "개발", "value_type": "text"}, "blanks": "exclude"}])
    matched = ask(world, "개발 부서 예산 금액 합계는?")
    data = ledger(world, matched.run_id)
    result = next(item for item in data["evidence"] if item["evidence_ref"]["kind"] == "query_result")
    assert [entry["judged_by"] for entry in result["assessments"]] == ["code"]
    assert data["requirements"][0]["status"] == "satisfied"


# --- R06: a document excluded during a run is never added back ---------------------------------------------------


def hide(world, document_ids: set):
    store = world.agent.deps.documents
    original = store.get_document

    def get_document(document_id):
        record = original(document_id)
        if record is not None and document_id in document_ids:
            return dataclasses.replace(record, deleted_at=datetime(2026, 1, 1, tzinfo=UTC))
        return record

    store.get_document = get_document


def test_r06_an_excluded_document_stays_out_of_the_run_and_its_later_searches(world):
    keep = publish(world, BUDGET, "교육혁신 사업 담당은 기획팀이다.")
    lost = publish(world, BUDGET, "교육혁신 사업 담당은 기획팀이다.", name="b.docx", allow_duplicate=True)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산", ref="g1"),
                                    goal("교육혁신 사업 담당", terms="교육혁신 사업 담당", ref="g2",
                                         depends_on=["g1"])]}
    hidden: set = set()
    hide(world, hidden)

    def toggle(kind, user):
        if kind == "assist" and not hidden and not getattr(toggle, "done", False):
            toggle.done = True
            hidden.add(lost)  # access lost while the first search is judged

    world.llm.on_call = toggle
    executor = world.agent.deps.executor
    execute = executor.execute

    def restore_then_execute(call, scope, token, **kwargs):
        if "담당" in json.dumps(call.input, ensure_ascii=False):
            hidden.discard(lost)  # access is back before the second search
        return execute(call, scope, token, **kwargs)

    executor.execute = restore_then_execute
    run = ask(world, "교육혁신 사업 예산과 담당은?")
    data = ledger(world, run.run_id)
    assert data["excluded_document_ids"] == [lost]
    second = [action for action in data["actions"] if action["tool"] == "search"][-1]
    assert second["input"]["filter"]["document_ids"] == [keep]
    assert lost not in json.dumps(stored_answer(world, run.run_id))


# --- R07: results built on an invalidated prerequisite are not reused --------------------------------------------


def test_r07_a_search_that_used_an_invalidated_prerequisite_output_is_not_reused(world):
    first = publish(world, "예산 증가가 가장 큰 사업 코드는 7021이다.")
    publish(world, "사업 7021의 추진 배경은 교육 격차 해소이다.", name="b.docx")
    world.llm.analysis = {"goals": [
        goal("예산 증가가 가장 큰 사업 코드", ref="g1"),
        goal("추진 배경", ref="g2", depends_on=["g1"], terms="추진 배경",
             inputs=[{"from_goal": "g1", "output_field": "values", "input_field": "terms"}])]}
    world.llm.stance = lambda requirement, text: "supports" if ("코드" in requirement and "코드" in text) or (
        "배경" in requirement and "배경" in text) else "irrelevant"

    def delete_first(kind, user):  # the prerequisite's only document is deleted while g2's result is judged
        if kind == "assist" and any(item["statement"] == "추진 배경" for item in user["requirements"]):
            world.ingestion.control.cancel(context(), first)

    world.llm.on_call = delete_first
    run = ask(world, "예산이 가장 많이 증가한 사업의 추진 배경은?")
    data = ledger(world, run.run_id)
    verdicts = [item["verdict"] for item in data["goals"]]
    assert verdicts[1] != "satisfied"
    answer = stored_answer(world, run.run_id)
    assert not any("추진 배경" in claim["text"] for claim in answer["claims"])


# --- R09: a code scan replaces an exact-match search only over the same range and conditions -------------------


def unsupported_exact(world):
    executor = world.agent.deps.executor
    execute = executor.execute

    def run(call, scope, token, **kwargs):
        if call.tool.value == "search" and call.input.get("mode") == "exact_match":
            performed = PerformedScope(method=CheckType.EXACT_MATCH_SCAN, exhaustive=False, conditions=[],
                                       target_ranges=[], completed_ranges=[], unprocessed_ranges=[],
                                       continuation=Continuation(has_more=False, next_cursor=None))
            return Executed(ToolResult(tool_call_id=call.tool_call_id, tool=call.tool,
                                       outcome=ToolOutcome.UNSUPPORTED,
                                       error=make_error("CAPABILITY_UNAVAILABLE", "no exact index"),
                                       performed=performed, elapsed_ms=0), [])
        return execute(call, scope, token, **kwargs)

    executor.execute = run


def test_r09_a_substitute_scan_keeps_the_page_condition_of_the_exact_search(world):
    publish(world, "식별자 KX-1 첫 언급.", "다른 문단.")
    unsupported_exact(world)
    world.llm.analysis = {"goals": [goal("KX-1 언급 목록", "enumeration",
                                         exact_terms=[{"target": "identifier", "value": "KX-1"}])]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "PDF 3쪽에서 KX-1 언급을 모두 찾아줘")
    data = ledger(world, run.run_id)
    [exact] = [check for check in data["checks"] if check["check_type"] == "exact_match_scan"]
    assert "pages=3-3" in exact["parameters"]["conditions"]
    # A scan range cannot state the page condition: no whole-document scan stands in for the page range.
    assert "range_scan" not in checks(data) and not [action for action in data["actions"] if action["tool"] == "read"]
    assert exact["state"] == "unsupported" and data["requirements"][0]["status"] == "unsupported"

    whole = ask(world, "KX-1 언급을 모두 찾아줘")  # without a page condition the scan replaces it
    data = ledger(world, whole.run_id)
    assert checks(data)["exact_match_scan"] == ["substituted"] and checks(data)["range_scan"] == ["completed"]


# --- R12: re-exposure checks the content that derived results depend on ------------------------------------------


def test_r12_a_query_citation_is_withheld_when_its_input_content_is_gone(world):
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    world.llm.analysis = {"goals": [goal("금액 합계", "aggregation", terms="예산 금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "supports"
    world.llm.proposals = proposals()
    world.llm.answer = lambda user: "\n".join(f"금액 합계는 520원이다.[{item['n']}]" for item in user["evidence"]
                                              if item["kind"] == "query_result")
    run = ask(world, "예산 금액 합계는?")
    view = world.agent.view(context(), run.run_id)
    assert view["answer"]["citations"][0]["evidence_ref"]["kind"] == "query_result"
    models = world.agent.deps.models
    models.get_element = lambda document_id, generation, element_id: None  # the stored table is gone
    assert world.agent.view(context(), run.run_id)["answer"] is None


def test_r12_claims_whose_uncited_dependency_evidence_fails_are_dependent():
    cited = evidence_ref("d1", "사업 7021의 추진 배경은 교육 격차 해소이다.")
    prerequisite = evidence_ref("d2", "예산 증가가 가장 큰 사업 코드는 7021이다.")
    data = {"run_id": "r1", "answer_status": "answered", "body": "추진 배경은 교육 격차 해소이다.[1] 끝이다.[1]",
            "citations": [{"citation_id": "r1:1", "number": 1, "evidence_ref": cited.to_contract(),
                           "display": {"document_title": None, "location_label": "1쪽"},
                           "region_image_available": False}],
            "claims": [{"claim_id": "K1", "text": "추진 배경은 교육 격차 해소이다.[1]", "goal_id": "G2",
                        "citation_numbers": [1], "dependency_document_ids": ["d1"],
                        "dependency_evidence_ids": ["E2", "E1"], "support": "supported",
                        "body_spans": [{"start": 0, "end": 21}]},
                       {"claim_id": "K2", "text": "끝이다.[1]", "goal_id": "G1", "citation_numbers": [1],
                        "dependency_document_ids": ["d1"], "dependency_evidence_ids": ["E2"],
                        "support": "supported", "body_spans": [{"start": 22, "end": 29}]}],
            "goals": [], "coverage": [], "clarifications": [], "stop_reason": "goals_resolved", "snapshot_id": "s1",
            "completed_at": "2026-01-01T00:00:00Z"}
    answer = Answer.model_validate(data)
    refs = {"E1": prerequisite, "E2": cited}
    out = redact(answer, lambda documents: True, lambda ref: ref.content_hash != prerequisite.content_hash,
                 refs.get)  # the uncited prerequisite evidence expired
    assert out is not None and [claim.claim_id for claim in out.claims] == ["K2"]


# --- R13: a resumed result is applied as the executor recomputes it ----------------------------------------------


class Crash(BaseException):
    pass


def test_r13_a_resumed_action_uses_the_recomputed_result(world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    world.agent.deps.settings = AgentSettings(limits=default_limits().model_copy(
        update={"max_wall_time_ms": 3_600_000}))
    executor = world.agent.deps.executor
    save = executor.runs.save_tool_result

    def save_then_crash(run_id, result, token):
        save(run_id, result, token)
        raise Crash()

    executor.runs.save_tool_result = save_then_crash
    run = world.agent.create_run(context(), "교육혁신 사업 예산은?")
    with pytest.raises(Crash):
        world.agent.execute(run.run_id, "runtime-1")
    executor.runs.save_tool_result = save
    rehydrate = executor.rehydrate

    def recomputed(tool, data, stored, scope):  # the executor's recomputation finds the result partial now
        executed = rehydrate(tool, data, stored, scope)
        performed = executed.result.performed.model_copy(update={"exhaustive": False})
        return Executed(executed.result.model_copy(update={"outcome": ToolOutcome.PARTIAL,
                                                            "performed": performed}), [])

    executor.rehydrate = recomputed
    world.clock.advance(minutes=10)
    assert world.agent.work_once("runtime-2")
    data = ledger(world, run.run_id)
    # The recomputed partial result failed the check (not completed from the stored one); the action was retried.
    [first] = [action for action in data["actions"] if action["tool"] == "search"]
    assert (first["status"], first["attempt_count"]) == ("succeeded", 2)


# --- R14: the model token limit is enforced at the call boundary ------------------------------------------------


def test_r14_model_calls_stop_when_the_token_limit_is_used_and_are_bounded_by_it(request):
    limits = default_limits().model_copy(update={"max_model_tokens": 25})
    world = agent_world(request, "memory", settings=AgentSettings(limits=limits))
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    bodies = []
    handler = world.models.http.handlers["/chat/completions"]

    def record(http_request):
        bodies.append(json.loads(http_request.content))
        return handler(http_request)

    world.models.http.handlers["/chat/completions"] = record
    run = ask(world, "교육혁신 사업 예산은?")
    assert [body.get("max_tokens") for body in bodies] == [25, 15, 5]
    used = world.agent.runs.get_run(run.run_id).usage.used.max_model_tokens
    assert used == 30 and len(bodies) == 3
    assert run.stop_reason.value in ("goals_resolved", "limit_exhausted")

    exhausted = default_limits().model_copy(update={"max_model_tokens": 10})
    world = agent_world(request, "memory", settings=AgentSettings(limits=exhausted))
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    run = ask(world, "교육혁신 사업 예산은?")
    assert world.llm.kinds() == ["goal_analysis"]  # nothing is called once the tokens are used
    assert run.stop_reason.value == "limit_exhausted"
