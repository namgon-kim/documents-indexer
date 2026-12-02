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


CODE, MODEL, NO = "code", "model", "unsupported"  # supported by code, left to the model's entailment, unsupported


def supports(ledger, mapping, text):
    """The code outcome of each claim (round 3: word overlap decides nothing; a meaning question goes to the
    model)."""
    outcomes = []
    for item in verify_text(text, mapping, ledger, set(ledger.evidence)).verified:
        if item.support == ClaimSupport.SUPPORTED:
            outcomes.append(CODE)
        elif item.needs_judgment:
            outcomes.append(MODEL)
        else:
            outcomes.append(item.support.value)
    return outcomes


def answering(world, answer, verdict=lambda claim: "entailed"):
    """The fake answer model also answers the entailment call (`[answer_entailment]`, payload `claims`)."""
    def respond(user):
        if "claims" in user:
            return "\n".join(f"{claim['id']}: {verdict(claim)}" for claim in user["claims"])
        return answer(user)
    world.llm.answer = respond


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

    answering(world, answer)
    run = ask(world, "부서별 예산 금액 합계는?")
    [result] = [item for item in seen[0]["evidence"] if item["kind"] == "query_result"]
    assert "영업" in json.dumps(result, ensure_ascii=False) and "개발" in json.dumps(result, ensure_ascii=False)
    claims = stored_answer(world, run.run_id)["claims"]
    assert [claim["text"] for claim in claims] == ["영업 부서의 금액 합계는 150원이다.[1]"]


# --- R04: values, units and targets of a claim are bound to the cited evidence ---------------------------------


def test_r04_claim_numbers_are_bound_to_their_unit_target_and_polarity():
    ledger, mapping = judged("A팀 100명, B팀 200명이 참여했다.")
    assert supports(ledger, mapping, "A팀은 100명이 참여했다.[1]\nB팀은 200명이 참여했다.[1]\nA팀은 200명이 참여했다.[1]") == [
        MODEL, MODEL, NO]
    ledger, mapping = judged("A팀 인원은 100명이다.")
    assert supports(ledger, mapping, "A팀 예산은 100만원이다.[1]") == [NO]
    ledger, mapping = judged("매출은 100억원, 영업이익은 20억원이다.")
    # a clause of a sentence is not a whole fact unit: its meaning goes to the model (R04-2)
    assert supports(ledger, mapping, "영업이익은 100억원이다.[1]\n영업이익은 20억원이다.[1]") == [NO, MODEL]
    ledger, mapping = judged("매출은 100억원이다.")
    assert supports(ledger, mapping, "영업이익은 100억원이다.[1]") == [MODEL]
    ledger, mapping = judged("가 사업은 승인되지 않았다.")
    assert supports(ledger, mapping, "가 사업은 승인되었다.[1]\n가 사업은 승인되지 않았다.[1]") == [MODEL, CODE]
    ledger, mapping = judged("2023년 사업 예산은 900원이다. 2024년 사업 예산은 1,200원이다.")
    assert supports(ledger, mapping, "2024년 사업 예산은 1,200원이다.[1]\n2024년 사업 예산은 900원이다.[1]") == [
        CODE, NO]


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
    answering(world, lambda user: "\n".join(f"금액 합계는 520원이다.[{item['n']}]" for item in user["evidence"]
                                             if item["kind"] == "query_result"))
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
    limits = default_limits().model_copy(update={"max_model_tokens": 50_000, "max_wall_time_ms": 5_000})
    world = agent_world(request, "memory", settings=AgentSettings(limits=limits))
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    bodies, timeouts = [], []
    handler = world.models.http.handlers["/chat/completions"]

    def record(http_request):
        bodies.append(json.loads(http_request.content))
        return handler(http_request)

    world.models.http.handlers["/chat/completions"] = record
    caller = world.agent.deps.caller
    for name in ("json", "text"):
        original = getattr(caller, name)

        def spy(*args, _original=original, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return _original(*args, **kwargs)

        setattr(caller, name, spy)
    run = ask(world, "교육혁신 사업 예산은?")
    used = 0
    for body in bodies:  # the output cap leaves room for the input: input bytes bound its tokens from above
        prompt = len(json.dumps(body["messages"], ensure_ascii=False).encode("utf-8"))
        assert 0 < body["max_tokens"] <= 50_000 - used - prompt
        used += 10
    assert world.agent.runs.get_run(run.run_id).usage.used.max_model_tokens == used <= 50_000
    assert timeouts and all(timeout is not None and timeout <= 5.0 for timeout in timeouts)

    small = default_limits().model_copy(update={"max_model_tokens": 300})  # the analysis input alone exceeds it
    world = agent_world(request, "memory", settings=AgentSettings(limits=small))
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    run = ask(world, "교육혁신 사업 예산은?")
    assert world.llm.kinds() == [] and run.status.value == "failed"


# --- round 2 ------------------------------------------------------------------------------------------------


def many_groups_xlsx(count: int) -> bytes:
    import io

    from openpyxl import Workbook
    from openpyxl.worksheet.table import Table
    book = Workbook()
    sheet = book.active
    sheet.title = "예산"
    sheet.append(["부서", "금액(원)"])
    for index in range(count):
        sheet.append([f"부서{index + 1:02d}팀", (index + 1) * 10])
    sheet.add_table(Table(displayName="Budget", ref=f"A1:B{count + 1}"))
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("budget", [48_000, 2_500])
def test_r03_1_the_answer_model_gets_every_group_or_a_truncation_record(request, budget):
    world = agent_world(request, "memory", settings=AgentSettings(answer_budget_bytes=budget))
    world.upload(many_groups_xlsx(30), name="groups.xlsx")
    world.run()
    world.llm.analysis = {"goals": [goal("부서별 금액 합계", "aggregation", terms="예산 금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "irrelevant"
    world.llm.proposals = proposals(group_by={"column_name": "부서"})
    seen = []

    def answer(user):
        seen.append(user)
        [item] = [item for item in user["evidence"] if item["kind"] == "query_result"]
        groups = item["result"]["groups"]
        return "\n".join(f"{group['key']['raw']}의 금액 합계는 {group['value']['value']}원이다.[{item['n']}]"
                         for group in groups)

    answering(world, answer)
    run = ask(world, "부서별 예산 금액 합계는?")
    [item] = [item for item in seen[0]["evidence"] if item["kind"] == "query_result"]
    shown = len(item["result"]["groups"])
    status = stored_answer(world, run.run_id)["answer_status"]
    if budget == 48_000:
        assert shown == 30 and "truncated" not in item and status == "answered"
    else:
        assert shown < 30 and item["truncated"] == {"groups": {"shown": shown, "total": 30}}
        assert status != "answered"  # the model did not see the whole result


def test_r04_1_one_normalized_quantity_per_value():
    ledger = Ledger.empty("r1", "s1")
    goal_ = ledger.add_goal(parent=None, goal_type=GoalType.LOOKUP, required=True, statement="질문", conditions=[],
                            depends_on=[], change="registered")
    requirement = ledger.add_requirement(goal_.goal_id, "질문", "standard")
    mapping = {}
    for number, (text, value) in enumerate([
            ("가 사업 비율 12.5%", {"raw": "12.5%", "value": "0.125", "value_type": "percent"}),
            ("나 사업 예산 100", {"raw": "100", "value": "100", "value_type": "integer", "unit": "원",
                                "scale": "1000", "unit_state": "confirmed"})], 1):
        ref = make_evidence(kind="element", document_ids=[f"d{number}"], snapshot_id="s1", element_ref={
            "document_id": f"d{number}", "generation": 1, "element_id": f"el_{number}", "element_type": "table"},
            source_locations=[{"document_id": f"d{number}", "source_unit_id": "u1", "unit_kind": "page",
                               "page_number": 1}], excerpt=text, values=[value],
            provenance={"origin": "source", "confidence": None}, quality_status="accepted")
        item, _ = ledger.add_evidence(ref, "T1")
        ledger.assess(item.evidence_id, requirement.requirement_id, Stance.SUPPORTS, "model")
        mapping[number] = item.evidence_id
    assert supports(ledger, mapping, "가 사업 비율 0.125%[1]\n가 사업 비율 12.5%[1]\n나 사업 예산 100원[2]\n"
                                     "나 사업 예산 100,000원[2]") == [NO, CODE, NO, MODEL]


def test_r04_2_word_overlap_decides_nothing_the_meaning_goes_to_the_model():
    for evidence, wrong, right in [("가 사업은 승인됐다.", "가 사업은 승인 여부를 검토했다.", "가 사업은 승인됐다."),
                                   ("규정 변경이 완료되었다.", "규정 변경을 신청했다.", "규정 변경이 완료되었다."),
                                   ("새 제도를 시행했다.", "새 제도 시행을 계획했다.", "새 제도를 시행했다."),
                                   ("매출은 100억원 증가했다.", "매출은 100억원 감소했다.", "매출은 100억원 증가했다.")]:
        ledger, mapping = judged(evidence)
        assert supports(ledger, mapping, f"{wrong}[1]\n{right}[1]") == [MODEL, CODE], evidence


def test_r05_1_code_confirms_only_equality_conditions_on_a_named_column_and_the_asked_operation(world):
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    world.llm.stance = lambda requirement, text: "irrelevant"
    conditions = [{"kind": "period", "value": "2026년", "origin": "user_explicit"}]
    world.llm.analysis = {"goals": [goal("2026년 금액 합계", "aggregation", terms="예산 금액", structured=True,
                                         conditions=conditions)]}
    world.llm.proposals = proposals(filters=[{"column": {"column_name": "일자"}, "operator": "gte", "value": {
        "raw": "2026-01-01", "value": "2026-01-01", "value_type": "date"}, "blanks": "exclude"}])
    run = ask(world, "2026년 예산 금액 합계는?")
    result = next(item for item in ledger(world, run.run_id)["evidence"]
                  if item["evidence_ref"]["kind"] == "query_result")
    assert [entry["judged_by"] for entry in result["assessments"]] in ([], ["model"])

    conditions = [{"kind": "value", "value": "개발", "origin": "user_explicit"}]
    world.llm.analysis = {"goals": [goal("개발 부서 금액 합계", "aggregation", terms="예산 금액", structured=True,
                                         conditions=conditions)]}
    world.llm.proposals = proposals(operation="average", filters=[{"column": {"column_name": "부서"}, "operator": "eq",
                                    "value": {"raw": "개발", "value": "개발", "value_type": "text"},
                                    "blanks": "exclude"}])
    run = ask(world, "개발 부서 예산 금액 합계는?")
    result = next(item for item in ledger(world, run.run_id)["evidence"]
                  if item["evidence_ref"]["kind"] == "query_result")
    assert [entry["judged_by"] for entry in result["assessments"]] in ([], ["model"])  # average ≠ 합계


def test_r06_1_a_document_inaccessible_at_scope_resolution_stays_out_when_restored(world):
    keep = publish(world, BUDGET)
    late = publish(world, BUDGET, "두 번째 사본입니다.", name="b.docx", allow_duplicate=True)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    hidden: set = set()
    hide(world, hidden)
    executor = world.agent.deps.executor
    execute = executor.execute

    def restore_then_execute(call, scope, token, **kwargs):
        hidden.clear()  # access is back before the first search
        return execute(call, scope, token, **kwargs)

    executor.execute = restore_then_execute
    run = world.agent.create_run(context(), "교육혁신 사업 예산은?")  # the snapshot still holds both
    hidden.add(late)  # access is lost before the target set is resolved
    run = world.agent.execute(run.run_id, "test-runtime")
    data = ledger(world, run.run_id)
    assert data["excluded_document_ids"] == [late]
    assert late not in json.dumps(stored_answer(world, run.run_id)) and keep in json.dumps(data)


def test_r12_1_re_exposure_checks_the_cells_the_query_read(world):
    from indexer.contract.source_units import EvidenceKind
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    world.llm.analysis = {"goals": [goal("금액 합계", "aggregation", terms="예산 금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "irrelevant"
    world.llm.proposals = proposals()
    answering(world, lambda user: "\n".join(f"금액 합계는 520원이다.[{item['n']}]" for item in user["evidence"]
                                             if item["kind"] == "query_result"))
    run = ask(world, "예산 금액 합계는?")
    security = world.agent.security
    original = security.ensure_assessed
    seen = []

    def withhold_cells(document_id, items, trigger, context_, **kwargs):
        seen.extend(items)
        check = original(document_id, items, trigger, context_, **kwargs)
        statuses = tuple("withheld" if item.evidence_kind == EvidenceKind.TABLE_VALUE else status
                         for item, status in zip(items, check.statuses, strict=True))
        return dataclasses.replace(check, statuses=statuses)

    security.ensure_assessed = withhold_cells
    assert world.agent.view(context(), run.run_id)["answer"] is None  # the cells read can no longer be provided
    assert any(item.evidence_kind == EvidenceKind.TABLE_VALUE for item in seen)


def test_r19_an_aggregation_is_satisfied_only_by_its_query_result(world):
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    world.llm.analysis = {"goals": [goal("금액 평균", "aggregation", terms="예산 금액", structured=True)]}
    # The model judges the table found by search as supporting; the query result (sum, not the asked average)
    # is not confirmed by code and judged irrelevant.
    world.llm.stance = lambda requirement, text: "irrelevant" if "matched" in text else "supports"
    world.llm.proposals = proposals()
    run = ask(world, "예산 금액 평균은?")
    data = ledger(world, run.run_id)
    assert data["requirements"][0]["status"] != "satisfied" and data["goals"][0]["verdict"] != "satisfied"


def test_r12_1_the_first_run_checks_its_evidence_again_right_before_answering(world):
    from indexer.contract.source_units import EvidenceKind
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    world.llm.analysis = {"goals": [goal("금액 합계", "aggregation", terms="예산 금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "irrelevant"
    world.llm.proposals = proposals()
    answering(world, lambda user: "\n".join(f"금액 합계는 520원이다.[{item['n']}]" for item in user["evidence"]
                                             if item["kind"] == "query_result"))
    security = world.agent.deps.executor.security
    original = security.ensure_assessed
    state = {"withhold": False}

    def withhold_cells(document_id, items, trigger, context_, **kwargs):
        check = original(document_id, items, trigger, context_, **kwargs)
        if not state["withhold"]:
            return check
        return dataclasses.replace(check, statuses=tuple(
            "withheld" if item.evidence_kind == EvidenceKind.TABLE_VALUE else status
            for item, status in zip(items, check.statuses, strict=True)))

    security.ensure_assessed = withhold_cells
    executor = world.agent.deps.executor
    execute = executor.execute

    def withhold_after_query(call, scope, token, **kwargs):
        executed = execute(call, scope, token, **kwargs)
        if call.tool.value == "query":
            state["withhold"] = True  # the cells read can no longer be provided once the result is in
        return executed

    executor.execute = withhold_after_query
    run = ask(world, "예산 금액 합계는?")
    answer = stored_answer(world, run.run_id)
    assert answer["answer_status"] != "answered" and not answer["claims"]


# --- round 3: claim meaning → one batched entailment judgment per answer pass ---------------------------------

PARAPHRASE = "교육혁신 사업에 배정된 예산은 1,200원이다."


def lookup(world, **goal_fields):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산", **goal_fields)]}


def entailment_calls(world):
    return [user for kind, user in world.llm.calls if kind == "answer_entailment"]


def test_r04_2_a_paraphrased_key_claim_is_supported_by_the_batched_model_judgment(world):
    lookup(world)
    answering(world, lambda user: f"{PARAPHRASE}[1]\n해당 예산은 2024년 기준이다.[1]")
    run = ask(world, "교육혁신 사업 예산은?")
    answer = stored_answer(world, run.run_id)
    [call] = entailment_calls(world)  # one call for both claims
    assert [claim["claim"] for claim in call["claims"]] == [PARAPHRASE, "해당 예산은 2024년 기준이다."]
    assert answer["answer_status"] == "answered" and [claim["support"] for claim in answer["claims"]] == [
        "supported", "supported"]
    record = world.agent.runs.get_run(run.run_id)
    assert len(record.model_usages) == 3  # analysis, answer, entailment (assist usage is on its action)
    history = [entry["reason"] for entry in ledger(world, run.run_id)["goals"][0]["history"]]
    assert "judged by model: supported" in history


def test_r04_2_a_clear_numeric_mismatch_is_unsupported_without_a_model_call(world):
    lookup(world)
    answering(world, lambda user: "예산은 9,999원이다.[1]")
    run = ask(world, "교육혁신 사업 예산은?")
    assert entailment_calls(world) == [] and stored_answer(world, run.run_id)["claims"] == []


def test_r04_2_a_claim_judged_before_is_not_judged_again(world):
    lookup(world)
    answering(world, lambda user: f"{PARAPHRASE}[1]\n예산은 9,999원이다.[1]")
    world.llm.revise = lambda user: f"{PARAPHRASE}[1]"  # the revision keeps the same claim
    run = ask(world, "교육혁신 사업 예산은?")
    assert "answer_revision" in world.llm.kinds() and len(entailment_calls(world)) == 1
    assert stored_answer(world, run.run_id)["answer_status"] == "answered"


@pytest.mark.parametrize("claim", ["가 사업은 승인 여부를 검토했다.", "가 사업 승인을 계획했다."])
@pytest.mark.parametrize("verdict", ["not_entailed", "contradicted"])
def test_r04_2_the_model_judgment_decides_a_meaning_code_cannot(world, claim, verdict):
    publish(world, "가 사업은 승인됐다.")
    world.llm.analysis = {"goals": [goal("가 사업 승인 여부", terms="가 사업 승인")]}
    world.llm.stance = lambda requirement, text: "supports"
    answering(world, lambda user: f"{claim}[1]", lambda item: verdict)
    world.llm.revise = lambda user: f"{claim}[1]"
    run = ask(world, "가 사업은 승인됐나?")
    answer = stored_answer(world, run.run_id)
    assert entailment_calls(world) and answer["claims"] == [] and answer["answer_status"] != "answered"
    assert ("answer_revision" in world.llm.kinds()) == (verdict == "contradicted")  # unsupported → revise once


def test_r04_2_without_budget_for_the_judgment_the_claim_stays_unverifiable(request):
    limits = default_limits().model_copy(update={"max_model_calls": 3})  # analysis, assist, answer
    world = agent_world(request, "memory", settings=AgentSettings(limits=limits))
    lookup(world)
    answering(world, lambda user: f"{PARAPHRASE}[1]")
    run = ask(world, "교육혁신 사업 예산은?")
    answer = stored_answer(world, run.run_id)
    assert entailment_calls(world) == [] and answer["claims"] == [] and answer["answer_status"] != "answered"


def test_r04_2_a_claim_of_an_optional_goal_is_not_sent_to_the_model(world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("우주 정거장 건설 예산", terms="우주 정거장", ref="g1"),
                                    goal("교육혁신 사업 예산", terms="교육혁신 사업 예산", ref="g2", parent="g1",
                                         required=False)]}  # a top-level goal is always required
    world.llm.stance = lambda requirement, text: "supports" if "교육혁신" in requirement else "irrelevant"
    answering(world, lambda user: f"{PARAPHRASE}[1]")
    run = ask(world, "교육혁신 사업 예산과 우주 정거장 건설 예산은?")
    data = ledger(world, run.run_id)
    assert [goal_["required"] for goal_ in data["goals"]] == [True, False]
    assert entailment_calls(world) == [] and stored_answer(world, run.run_id)["claims"] == []


def test_re_exposure_of_a_dataset_table_citation_checks_its_cells_not_its_summary(world):
    from indexer.contract.source_units import EvidenceKind
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    world.llm.analysis = {"goals": [goal("부서별 예산 표", terms="예산 금액")]}
    world.llm.stance = lambda requirement, text: "supports"
    def table_only(user):
        tables = [item for item in user["evidence"] if "부서" in item["text"] and "금액" in item["text"]]
        return f"예산 표가 있다.[{tables[0]['n']}]"

    answering(world, table_only)
    run = ask(world, "부서별 예산 표가 있나?")
    view = world.agent.view(context(), run.run_id)["answer"]
    assert view is not None and [citation["evidence_ref"]["element_ref"]["element_type"]
                                 for citation in view["citations"]] == ["table"]
    security = world.agent.security
    original = security.ensure_assessed
    seen = []

    def withhold_cells(document_id, items, trigger, context_, **kwargs):
        seen.extend(items)
        check = original(document_id, items, trigger, context_, **kwargs)
        return dataclasses.replace(check, statuses=tuple(
            "withheld" if item.evidence_kind == EvidenceKind.TABLE_VALUE else status
            for item, status in zip(items, check.statuses, strict=True)))

    security.ensure_assessed = withhold_cells
    assert world.agent.view(context(), run.run_id)["answer"] is None  # the cells, not the summary, decide
    assert any(item.evidence_kind == EvidenceKind.TABLE_VALUE for item in seen)


# --- Round 4 ------------------------------------------------------------------------------------------------------


def test_r04_1_a_derived_summary_is_not_a_number_source_of_its_own():
    from decimal import Decimal

    from indexer.contract.values import TypedValue
    from indexer.tools.common import derived_evidence
    ledger = Ledger.empty("r1", "s1")
    goal_ = ledger.add_goal(parent=None, goal_type=GoalType.AGGREGATION, required=True, statement="합계",
                            conditions=[], depends_on=[], change="registered")
    requirement = ledger.add_requirement(goal_.goal_id, "합계", "standard")
    value = TypedValue(raw="100", value=Decimal(100), value_type="decimal", unit="원", scale=Decimal(1000),
                       unit_state="confirmed")
    ref = derived_evidence("query_result", run_id="r1", tool_call_id="T1", snapshot_id="s1", inputs=[],
                           excerpt="sum = 100 원 (matched 3)", values=[value],
                           provenance={"origin": "source", "confidence": None}, quality_status="accepted",
                           query_plan_hash="h", document_ids=["d1"])
    item, _ = ledger.add_evidence(ref, "T1")
    ledger.assess(item.evidence_id, requirement.requirement_id, Stance.SUPPORTS, "code")
    mapping = {1: item.evidence_id}
    # The excerpt's display number (an old summary without the scale) never binds: only the amount does.
    assert supports(ledger, mapping, "합계는 100원이다.[1]\n합계는 100,000원이다.[1]") == [NO, MODEL]
    content = {"operation": "sum", "matched_count": 3, "value": value.to_contract(),
               "unit": {"unit": "원", "scale": "1000", "unit_state": "confirmed"}}
    outcomes = [item.support for item in verify_text("합계는 100원이다.[1]\n합계는 100,000원이다.[1]", mapping, ledger,
                                                      set(ledger.evidence), lambda evidence_id: content).verified]
    assert outcomes[0] == ClaimSupport.UNSUPPORTED and outcomes[1] != ClaimSupport.UNSUPPORTED


def test_r04_2_only_whole_source_sentences_are_confirmed_by_code():
    for evidence, part in [("사업이 승인됐다면 후속 절차를 진행한다.", "사업이 승인됐다."),
                           ("계약이 체결됐다는 주장이 제기됐다.", "계약이 체결됐다."),
                           ("그는 \"계약이 체결됐다.\"라고 말했다.", "계약이 체결됐다.")]:
        ledger, mapping = judged(evidence)
        assert supports(ledger, mapping, f"{part}[1]\n{evidence}[1]") == [MODEL, CODE], evidence
    ledger, mapping = judged("첫 문장이다. " + "가" * 1300 + " 사업이 승인됐다")  # cut off: no complete end
    assert supports(ledger, mapping, "첫 문장이다.[1]") == [CODE]


def test_r17_a_plan_adjustment_stays_within_the_logical_depth(world, monkeypatch):
    from indexer.agent.runtime import RunExecution
    from indexer.contract.agent import PlanChanges
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    apply = RunExecution._apply_assist
    proposed = []

    def nesting(self, response, plan):  # every assist response proposes a goal under the deepest goal, 6 times
        apply(self, response, plan)
        for _ in range(6):
            deepest = max(self.ledger.goals, key=lambda goal_id: int(goal_id[1:]))
            proposed.append(deepest)
            changes = PlanChanges(reason="더 좁힌다", affected_goal_ids=[deepest], requirements=[], checks=[],
                                  goals=[{"parent": deepest, "goal_type": "lookup", "statement": "하위 목표",
                                          "search_terms": ["예산"]}])
            apply(self, response.model_copy(update={"judgments": [], "proposed_actions": [],
                                                    "proposed_requirements": [], "proposed_terms": [],
                                                    "plan_changes": changes}), plan)

    monkeypatch.setattr(RunExecution, "_apply_assist", nesting)
    run = ask(world, "교육혁신 사업 예산은?")
    goals = {item["goal_id"]: item for item in ledger(world, run.run_id)["goals"]}

    def level(goal_id):
        parent = goals[goal_id]["parent_goal_id"]
        return 1 + (level(parent) if parent else 0)
    limit = world.agent.deps.settings.limits.max_logical_depth
    assert proposed and max(level(goal_id) for goal_id in goals) == limit  # deeper proposals were refused


def test_r18_a_calculation_with_a_warning_does_not_satisfy_its_requirement():
    from indexer.agent.judgment import requirement_status
    from indexer.contract.agent import CheckState, RequirementCoverage, RequirementStatus
    ledger = Ledger.empty("r1", "s1")
    goal_ = ledger.add_goal(parent=None, goal_type=GoalType.COMPARISON, required=True, statement="증감",
                            conditions=[], depends_on=[], change="registered")
    requirement = ledger.add_requirement(goal_.goal_id, "증감", "standard")
    check = ledger.add_check(requirement.requirement_id, CheckType.CALCULATION, CheckParameters(conditions=["sum"]))
    result = make_evidence(kind="calculation", document_ids=["d1"], run_id="r1", tool_call_id="T1", snapshot_id="s1",
                           source_locations=[], excerpt="sum(1, 2) = 3", values=[],
                           provenance={"origin": "source", "confidence": None}, quality_status="accepted")
    derived, _ = ledger.add_evidence(result, "T1")
    ledger.assess(derived.evidence_id, requirement.requirement_id, Stance.SUPPORTS, "model")
    axis = {"state": "complete", "reasons": []}
    requirement = ledger.update_requirement(requirement.requirement_id, coverage=RequirementCoverage.model_validate(
        {"scope": axis, "source_processing": axis, "execution": axis}))
    ledger.update_check(check.check_id, state=CheckState.RUNNING)
    ledger.update_check(check.check_id, state=CheckState.EXHAUSTED, tool_call_ids=["T1"])  # unconfirming warning
    assert requirement_status(ledger, requirement, {derived.evidence_id}) == RequirementStatus.PARTIAL
    ledger.update_check(check.check_id, state=CheckState.PENDING)
    ledger.update_check(check.check_id, state=CheckState.RUNNING)
    ledger.update_check(check.check_id, state=CheckState.COMPLETED, tool_call_ids=["T1"])
    assert requirement_status(ledger, requirement, {derived.evidence_id}) == RequirementStatus.SATISFIED


def test_r18_a_calculation_warning_leaves_its_check_exhausted(world):
    publish(world, "가 사업 예산은 100이다.", "나 사업 예산은 7이다.")
    world.llm.analysis = {"goals": [
        goal("가 사업 예산", ref="g1", terms="가 사업 예산"), goal("나 사업 예산", ref="g2", terms="나 사업 예산"),
        goal("두 사업 예산 합계", "comparison", ref="g3", terms="사업 예산", calculation="sum", depends_on=["g1", "g2"])]}
    world.llm.stance = lambda requirement, text: "supports" if requirement[:1] in text or "합계" in requirement \
        else "irrelevant"

    def calculate(user):
        open_ = [item for item in user["open_checks"] if item["check_type"] == "calculation"]
        known = list(dict.fromkeys(item["evidence_id"] for item in user["candidates"] + user["known_evidence"]
                                   if "evidence_id" in item and "사업 예산은" in item.get("text", "")))
        if not open_ or len(known) < 2:
            return []
        return [{"check_id": open_[0]["check_id"], "tool": "calculate", "input": {"operation": "sum", "operands": [
            {"source": {"evidence_id": evidence_id}} for evidence_id in known[:2]]}}]
    world.llm.proposals = calculate
    run = ask(world, "가 사업과 나 사업 예산 합계는?")
    data = ledger(world, run.run_id)
    actions = [item for item in data["actions"] if item["tool"] == "calculate"]
    assert actions
    results = [world.agent.runs.get_tool_result(run.run_id, item["tool_call_id"]) for item in actions]
    assert all("unconfirmed_unit" in result["output"]["warnings"] for result in results if result.get("output"))
    assert checks(data)["calculation"] == ["exhausted"]  # run, but not a confirmed result
    assert next(item for item in data["requirements"] if item["goal_id"] == "G3")["status"] != "satisfied"


def _withhold_all(world, state):
    """Every pre-provision check withholds once `state["on"]` (the scanned content is found sensitive)."""
    for security in {id(item): item for item in (world.agent.security, world.agent.deps.executor.security)}.values():
        original = security.ensure_assessed

        def check(document_id, items, *args, _original=original, **kwargs):
            found = _original(document_id, items, *args, **kwargs)
            return dataclasses.replace(found, statuses=tuple("withheld" for _ in items)) if state["on"] else found
        security.ensure_assessed = check


def _absence(world):
    publish(world, "보안 점검 결과 이상 없음.")
    world.llm.analysis = {"goals": [goal("QQ-777 사업이 없음", "absence_proof",
                                         exact_terms=[{"target": "identifier", "value": "QQ-777"}])]}
    world.llm.stance = lambda requirement, text: "irrelevant"
    answering(world, lambda user: "\n".join(f"해당 사업은 문서에 없다.[{item['n']}]" for item in user["evidence"]
                                             if item["kind"] == "check_result"))


def test_r20_1_re_exposure_checks_the_content_a_verified_empty_result_concluded_about(world):
    _absence(world)
    state = {"on": False}
    _withhold_all(world, state)
    run = ask(world, "QQ-777 사업은 없는가?")
    view = world.agent.view(context(), run.run_id)
    assert view["answer"]["citations"][0]["evidence_ref"]["kind"] == "check_result"
    state["on"] = True  # the content the scan concluded about can no longer be provided
    assert world.agent.view(context(), run.run_id)["answer"] is None


def test_r20_1_the_run_checks_a_verified_empty_result_again_before_answering(world):
    _absence(world)
    state = {"on": False}
    _withhold_all(world, state)
    executor = world.agent.deps.executor
    execute = executor.execute

    def withhold_after_scan(call, scope, token, **kwargs):
        executed = execute(call, scope, token, **kwargs)
        state["on"] = True
        return executed
    executor.execute = withhold_after_scan
    run = ask(world, "QQ-777 사업은 없는가?")
    answer = stored_answer(world, run.run_id)
    assert not any(citation["evidence_ref"]["kind"] == "check_result" for citation in answer.get("citations") or ())


# --- Round 5 ------------------------------------------------------------------------------------------------------


def _derived(kind, values, content):
    ledger = Ledger.empty("r1", "s1")
    goal_ = ledger.add_goal(parent=None, goal_type=GoalType.AGGREGATION, required=True, statement="건수",
                            conditions=[], depends_on=[], change="registered")
    requirement = ledger.add_requirement(goal_.goal_id, "건수", "standard")
    extra = {"query_plan_hash": "h"} if kind == "query_result" else {}
    ref = make_evidence(kind=kind, document_ids=["d1"], run_id="r1", tool_call_id="T1", snapshot_id="s1",
                        source_locations=[], excerpt="generated", values=values,
                        provenance={"origin": "source", "confidence": None}, quality_status="accepted", **extra)
    item, _ = ledger.add_evidence(ref, "T1")
    ledger.assess(item.evidence_id, requirement.requirement_id, Stance.SUPPORTS, "model")
    mapping = {1: item.evidence_id}

    def outcomes(text):
        return [(claim.support, claim.needs_judgment) for claim in verify_text(
            text, mapping, ledger, set(ledger.evidence), lambda evidence_id: content).verified]
    return outcomes


def test_r22_query_conditions_are_told_apart_from_result_values():
    count = {"raw": None, "value": "30", "value_type": "integer", "unit_state": "not_applicable"}
    year = {"raw": "2025", "value": "2025", "value_type": "integer", "unit_state": "not_applicable"}
    outcomes = _derived("query_result", [count], {
        "operation": "count", "matched_count": 30, "value": count,
        "unit": {"unit": None, "scale": None, "unit_state": "not_applicable"},
        "filters": [{"column": {"column_name": "계약연도"}, "operator": "eq", "value": year, "blanks": "exclude"}]})
    unsupported = (ClaimSupport.UNSUPPORTED, False)
    assert outcomes("2025년 계약 건수는 30건이다.[1]")[0] != unsupported  # the condition is stated, not bound
    assert outcomes("계약 건수는 2025건이다.[1]") == [unsupported]  # a condition is never a result value
    assert outcomes("2024년 계약 건수는 30건이다.[1]") == [unsupported]


def test_r23_an_unconfirmed_derived_value_is_never_promoted_by_entailment():
    from decimal import Decimal

    from indexer.contract.values import TypedValue
    value = TypedValue(raw=None, value=Decimal(3), value_type="decimal", unit_state="not_applicable")
    outcomes = _derived("calculation", [value], {"result": value.to_contract(), "warnings":
                                                 ["formula_not_calculated"]})
    assert outcomes("합계는 3이다.[1]") == [(ClaimSupport.UNVERIFIABLE, False)]  # not left to the model
    confirmed = _derived("calculation", [value], {"result": value.to_contract(), "warnings": []})
    assert confirmed("합계는 3이다.[1]") == [(ClaimSupport.UNVERIFIABLE, True)]  # a meaning question only
