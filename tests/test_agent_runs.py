"""Question runs end to end (contract 7–9; plan A-04–A-12; appendix A cases 18–32) over the real ingestion,
search, tools and run stores on memory and PostgreSQL, with the fake LLM of `tests.support.agent`."""
import json
import logging

import pytest
from indexer.agent.settings import AgentSettings, default_limits

from tests.support.agent import agent_world, ask, goal, ledger, sql_proposal, stored_answer
from tests.support.contract_suite import implementations
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import OTHER, context, docx_bytes
from tests.support.logs import written

world = implementations(memory=lambda request: agent_world(request, "memory"),
                        postgres=lambda request: agent_world(request, "postgres"))

BUDGET = "2024년 교육혁신 사업 예산은 1,200원이다."


def publish(world, *paragraphs, name="a.docx", actor=None, **options) -> str:
    document_id = world.upload(docx_bytes(*paragraphs), name=name, **({"actor": actor} if actor else {}),
                               **options).document_id
    world.run()
    return document_id


def checks(data: dict) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for check in data["checks"]:
        found.setdefault(check["check_type"], []).append(check["state"])
    return found


def test_simple_lookup_is_answered_after_one_search_with_verified_claims(world):
    document_id = publish(world, BUDGET, "관련 없는 다른 문단입니다.")
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    run = ask(world, "교육혁신 사업 예산은 얼마인가?")
    assert (run.status.value, run.stop_reason.value) == ("completed", "goals_resolved")
    # Case 18: analysis, the candidate judgment of the one search, the answer — no other model call.
    assert world.llm.kinds() == ["goal_analysis", "assist", "answer_generation"]
    answer = stored_answer(world, run.run_id)
    assert answer["answer_status"] == "answered"
    data = ledger(world, run.run_id)
    assert checks(data) == {"scope_resolution": ["completed"], "ranked_search": ["completed"],
                            "candidate_judgment": ["completed"]}  # no exact scan without exact names
    assert [(action["tool"], action["rule_id"]) for action in data["actions"]] == [
        ("internal", "common.resolve_prerequisite"), ("search", "tool.ranked_search"),
        ("internal", "assist.candidate_judgment")]
    [claim] = [claim for claim in answer["claims"] if "1,200" in claim["text"]]
    assert claim["support"] == "supported" and claim["citation_numbers"] == [1]
    assert claim["dependency_document_ids"] == [document_id]
    for item in answer["claims"]:  # every fact is inside a claim span, spans do not overlap (9.4)
        span = item["body_spans"][0]
        assert answer["body"][span["start"]:span["end"]] == item["text"]
    citation = answer["citations"][0]
    assert citation["number"] == 1 and citation["evidence_ref"]["document_ids"] == [document_id]
    assessments = [entry for item in data["evidence"] for entry in item["assessments"]]
    assert {entry["judged_by"] for entry in assessments} == {"model"}  # case 22: semantic judgment by the model
    run_record = world.agent.runs.get_run(run.run_id)
    assert len(run_record.model_usages) == 2 and run_record.usage.used.max_tool_calls == 1
    assert run_record.lease is None
    # 6.2: what the model is given holds no route, provider, source format or processing attempt
    given = json.dumps([user for _, user in world.llm.calls], ensure_ascii=False)
    assert "1,200" in given
    for internal in ("native_extraction", "route", "provider", "docx", "attempt_id"):
        assert internal not in given


def test_general_search_without_match_is_not_found_and_registers_no_absence_proof(world):
    publish(world, "회의실 예약은 총무팀에 문의한다.")
    world.llm.analysis = {"goals": [goal("우주 정거장 건설 예산", terms="우주 정거장 건설 예산")]}
    world.llm.stance = lambda requirement, text: "irrelevant"
    run = ask(world, "우주 정거장 건설 예산은?")
    answer = stored_answer(world, run.run_id)
    assert answer["answer_status"] == "not_found" and answer["claims"] == []
    assert answer["body"] == "확인한 범위에서 질문에 해당하는 내용을 찾지 못했습니다."
    assert answer["coverage"][0]["not_found_in_checked_range"] is True
    data = ledger(world, run.run_id)
    assert [item["strictness"] for item in data["requirements"]] == ["standard"]  # case 24: no strict requirement
    assert "answer_generation" not in world.llm.kinds()  # nothing to state: no answer model call


def test_ambiguous_question_returns_clarifications_and_a_follow_up_makes_the_condition_explicit(world):
    publish(world, "2023년 사업 예산은 900원이다.", "2024년 사업 예산은 1,200원이다.")
    ambiguity = {"question": "어느 연도의 사업인가요?", "options": [
        {"label": "2023년", "condition_kind": "period"}, {"label": "2024년", "condition_kind": "period"}]}
    world.llm.analysis = {"goals": [goal("사업 예산", terms="사업 예산", ambiguity=ambiguity)]}
    first = ask(world, "사업 예산은?", conversation_id="conv-1")
    answer = stored_answer(world, first.run_id)
    assert first.status.value == "completed" and answer["answer_status"] == "ambiguous"
    [clarification] = answer["clarifications"]
    assert clarification["question"] == "어느 연도의 사업인가요?"
    assert {item["label"] for item in clarification["candidates"]} == {"2023년", "2024년"}
    assert all(item["evidence_ids"] for item in clarification["candidates"])
    assert world.agent.runs.get_run(first.run_id).lease is None  # no waiting state (8.1)

    seen = []
    world.llm.analysis = lambda user: seen.append(user) or {"goals": [goal("2024년 사업 예산", conditions=[
        {"kind": "period", "value": "2024년", "origin": "user_explicit"},
        {"kind": "value", "value": "천원 단위", "origin": "user_explicit"}])]}
    second = ask(world, "2024년 것으로 알려줘", conversation_id="conv-1")
    previous = seen[0]["previous_turns"][0]
    assert previous["answer_status"] == "ambiguous" and previous["clarifications"][0]["candidates"]
    conditions = {item["value"]: item["origin"] for item in ledger(world, second.run_id)["goals"][0]["conditions"]}
    assert conditions["2024년"] == "user_explicit" and conditions["천원 단위"] == "inferred"
    # 7.8: the conversation text never becomes a search query.
    query = next(action["input"]["query"] for action in ledger(world, second.run_id)["actions"]
                 if action["tool"] == "search")
    assert "어느 연도" not in query and "사업 예산은?" not in query
    turns = world.agent.deps.conversations.get_state("conv-1").turns
    assert [turn["run_id"] for turn in turns] == [first.run_id, second.run_id]


def test_failed_turns_are_not_given_to_the_goal_analysis_as_previous_turns(world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": "not a plan"}
    failed = ask(world, "교육혁신 사업 예산은?", conversation_id="conv-f")
    assert failed.status.value == "failed"
    seen = []
    world.llm.analysis = lambda user: seen.append(user) or {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    ask(world, "교육혁신 사업 예산은?", conversation_id="conv-f")
    assert seen[0]["previous_turns"] == []  # the failed turn has no answer to resolve a reference with


def test_aggregation_runs_the_query_plan_the_model_resolves_and_completes_only_over_all_rows(world):
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()

    world.llm.analysis = {"goals": [goal("금액 합계", "aggregation", terms="예산 금액", structured=True)]}
    # the query result answers; the table itself is context (its rows are given only in part, 9.2)
    world.llm.stance = lambda requirement, text: "supports" if "합계 =" in text else "context"
    world.llm.proposals = lambda user: sql_proposal(user, 'select sum("금액(원)") as "합계" from t1')
    run = ask(world, "예산 금액 합계는?")
    answer = stored_answer(world, run.run_id)
    data = ledger(world, run.run_id)
    assert checks(data)["structured_query"] == ["completed"]
    assert data["requirements"][0]["strictness"] == "strict" and data["requirements"][0]["status"] == "satisfied"
    [query] = [action for action in data["actions"] if action["tool"] == "query"]
    assert query["selected_by"] == "model" and "rule_id" not in query  # the plan came from the assist (8.4)
    result = next(item for item in data["evidence"] if item["evidence_ref"]["kind"] == "query_result")
    # a query result is judged by the model, which sees its SQL and interpretation (design table-datasets §12)
    assert result["assessments"][0]["judged_by"] == "model"
    assert answer["answer_status"] == "answered"
    assert any("520" in claim["text"] and claim["derived_from"] for claim in answer["claims"])

    # Case 23: a query whose result is cut (more rows than are returned) never completes the strict requirement.
    world.llm.calls.clear()
    world.llm.proposals = lambda user: sql_proposal(user, 'select a."부서" from t1 a, t1 b, t1 c order by 1')
    partial = ask(world, "예산 행 목록은?")
    data = ledger(world, partial.run_id)
    assert checks(data)["structured_query"] == ["exhausted"]
    assert data["requirements"][0]["status"] != "satisfied" and data["goals"][0]["verdict"] != "satisfied"
    [cut] = [item for item in data["evidence"] if item["evidence_ref"]["kind"] == "query_result"][:1]
    assert "(일부)" in cut["evidence_ref"]["excerpt"]  # 125 rows, 100 returned: `truncated`
    assert stored_answer(world, partial.run_id)["answer_status"] != "answered"


def test_an_analysis_ambiguity_the_documents_do_not_bear_out_does_not_stop_the_answer(world):
    """The goal analysis guesses an ambiguity before reading anything; when the evidence names none (or one) of its
    candidates — the phrase is one column of the table — the goal is judged on its evidence (user decision)."""
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()

    ambiguity = {"question": "예산과 금액을 모두 볼까요, 하나라도 볼까요?", "options": [
        {"label": "모두 해당", "condition_kind": "target_set"}, {"label": "하나라도 해당", "condition_kind": "target_set"}]}
    world.llm.analysis = {"goals": [goal("금액 합계", "aggregation", terms="예산 금액", structured=True,
                                         ambiguity=ambiguity)]}
    world.llm.stance = lambda requirement, text: "supports" if "행:" in text else "context"
    world.llm.proposals = lambda user: sql_proposal(user, 'select sum("금액(원)") as "합계" from t1')
    run = ask(world, "예산 및 금액 합계는?")
    answer = stored_answer(world, run.run_id)
    assert ledger(world, run.run_id)["goals"][0]["verdict"] == "satisfied"
    assert answer["answer_status"] == "answered" and not answer["clarifications"]
    assert any("520" in claim["text"] for claim in answer["claims"])


def test_refused_proposals_are_given_back_for_correction(world, caplog):
    """A proposal whose input fails the tool contract is logged with the reason and given back to the next assist
    call, which may correct it (an input wrapped in its tool name is unwrapped, not refused)."""
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    seen = []

    def proposals(user):
        found = sql_proposal(user, 'select sum("금액(원)") as "합계" from t1')
        if not found:
            return []
        seen.append(user.get("rejected_proposals"))
        if len(seen) == 1:  # wrapped in its tool name and without its interpretation
            data = dict(found[0]["input"])
            data.pop("interpretation")
            found[0]["input"] = {"query": data}
        return found

    world.llm.analysis = {"goals": [goal("금액 합계", "aggregation", terms="예산 금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "supports" if "행:" in text else "context"
    world.llm.proposals = proposals
    with caplog.at_level(logging.INFO, logger="indexer.agent"):
        run = ask(world, "예산 금액 합계는?")
    assert seen[0] is None and "interpretation: Field required" in seen[1][0]["reason"]
    assert stored_answer(world, run.run_id)["answer_status"] == "answered"
    logged = written(caplog.records)
    assert any(line["message"] == "assist proposal dropped" and line["fields"]["error_code"] for line in logged)
    assert any(line["message"] == "tool action ended" and line["fields"]["tool"] == "query"
               and line["fields"]["outcome"] == "ok" and line["run_id"] == run.run_id for line in logged)


def test_a_condition_naming_no_stored_value_is_corrected_from_the_similar_stored_values(world):
    """A text condition that no row holds ("영" where the column holds "영업") is not answered as 0: the empty
    result names the column's similar stored values (`unmatched_values`, `filter_value_not_found`), the check opens
    again and the model rewrites the condition with a stored value."""
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    seen = []

    def proposals(user):
        rejected = user.get("rejected_proposals")
        seen.append(rejected)
        value = "영업" if rejected else "영"
        return sql_proposal(user, f'select count(*) as "건수" from t1 where "부서" = \'{value}\'')

    world.llm.analysis = {"goals": [goal("영 부서 건수", "aggregation", terms="부서 건수", structured=True)]}
    world.llm.stance = lambda requirement, text: "supports" if "행:" in text else "context"
    world.llm.proposals = proposals
    run = ask(world, "영 부서 건수는?")
    data = ledger(world, run.run_id)
    outputs = [world.agent.runs.get_tool_result(run.run_id, item["tool_call_id"])["output"]
               for item in data["evidence"] if item["evidence_ref"]["kind"] == "query_result"]
    first, second = outputs[0], outputs[-1]
    assert "filter_value_not_found" in first["warnings"]
    assert first["unmatched_values"] == [{"column": "부서", "value": "영", "similar_values": ["영업"]}]
    assert any(rejected and "unmatched_values" in rejected[0]["reason"] for rejected in seen)
    assert second["rows"][0][0]["value"] == "2" and not set(second["warnings"]) & {"filter_value_not_found"}
    assert stored_answer(world, run.run_id)["answer_status"] == "answered"


def test_a_correctable_query_error_reopens_the_check_for_the_model(world):
    """A query refused for a reason the model can fix (here a column the table does not have, `SQL_INVALID`)
    opens its check again and the next assist round gets the reason."""
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    seen = []

    def proposals(user):
        found = sql_proposal(user, 'select count(*) as "건수" from t1 where "금액" >= 100')
        if found:
            seen.append(user.get("rejected_proposals"))
            if len(seen) > 1:
                found = sql_proposal(user, 'select count(*) as "건수" from t1 where "금액(원)" >= 100')
        return found

    world.llm.analysis = {"goals": [goal("금액 100 이상 건수", "aggregation", terms="금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "supports" if "행:" in text else "context"
    world.llm.proposals = proposals
    run = ask(world, "금액 100원 이상 건수는?")
    assert len(seen) >= 2 and seen[1][0]["reason"].startswith("SQL_INVALID")
    assert "학과" not in seen[1][0]["reason"]
    queries = [action for action in ledger(world, run.run_id)["actions"] if action["tool"] == "query"]
    assert [action["status"] for action in queries][:2] == ["failed", "succeeded"]


def test_the_log_of_a_refused_query_keeps_no_name_of_the_table(world, caplog):
    """The model is told which column its query got wrong; a column name is a heading of the document, so the
    operator's log carries the error code only."""
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    seen = []

    def proposals(user):
        found = sql_proposal(user, 'select "금액(원)", count(*) as "건수" from t1 order by 2')
        if found:
            seen.append(user.get("rejected_proposals"))
            # one proposal the code takes and two it refuses
            found += [found[0] | {"check_id": "C99"}, found[0] | {"check_id": "금액(원) 홍길동"}]  # model-written text
        return found

    world.llm.analysis = {"goals": [goal("금액 건수", "aggregation", terms="금액", structured=True)]}
    world.llm.proposals = proposals
    with caplog.at_level("INFO"):
        ask(world, "금액 건수는?")
    assert any("금액(원)" in item["reason"] for item in seen[1])  # the model can correct its query
    logged = written(caplog.records)
    assert "금액(원)" not in json.dumps(logged, ensure_ascii=False)
    [ended, *_] = [line["fields"] for line in logged if line["message"] == "tool action ended"
                   and line["fields"]["tool"] == "query"]
    assert ended["error_code"] == "SQL_INVALID"
    reopened = next(line["fields"] for line in logged if line["message"] == "check reopened for correction")
    assert reopened["error_code"] == "SQL_INVALID"
    judged = next(line["fields"] for line in logged if line["message"] == "assist round judged" and line["fields"]["proposed"])
    assert (judged["proposed"], judged["accepted"]) == (3, 1)


def test_a_query_is_corrected_at_most_max_input_corrections_times(world):
    """A query the model keeps writing wrong is planned again `MAX_INPUT_CORRECTIONS` times, then left failed."""
    from indexer.agent.runtime import MAX_INPUT_CORRECTIONS

    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    world.llm.analysis = {"goals": [goal("금액 100 이상 건수", "aggregation", terms="금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "supports" if "행:" in text else "context"
    world.llm.proposals = lambda user: sql_proposal(user, 'select count(*) as "건수" from t1 where "금액" >= 100')
    run = ask(world, "금액 100원 이상 건수는?")
    queries = [action for action in ledger(world, run.run_id)["actions"] if action["tool"] == "query"]
    assert [action["status"] for action in queries] == ["failed"] * (1 + MAX_INPUT_CORRECTIONS)


def test_access_lost_during_the_run_removes_its_evidence_and_rejudges(world):
    keep = publish(world, BUDGET)
    lost = publish(world, BUDGET, "두 번째 사본입니다.", name="b.docx", allow_duplicate=True)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}

    def delete_once(kind, user):
        if kind == "assist" and not getattr(delete_once, "done", False):
            delete_once.done = True
            world.ingestion.control.cancel(context(), lost)  # deleted while the run judges candidates

    world.llm.on_call = delete_once
    run = ask(world, "교육혁신 사업 예산은?")
    answer = stored_answer(world, run.run_id)
    text = json.dumps(answer)
    assert answer["answer_status"] == "answered" and keep in text and lost not in text  # no trace (case 8)
    data = ledger(world, run.run_id)
    # 7.6: the search whose range held the document is no longer counted as done; the independent evidence
    # of the other document still answers the goal.
    [search] = [check for check in data["checks"] if check["check_type"] == "ranked_search"]
    assert search["state"] == "pending" and search["performed"] is None
    assert data["requirements"][0]["relevant_source"]["ranges"] == [{"document_id": keep}]
    lost_evidence = {item["evidence_id"] for item in data["evidence"] if lost in json.dumps(item)}
    assert lost_evidence and not lost_evidence & set(data["requirements"][0]["evidence_ids"])


@pytest.mark.parametrize("allow_partial", [True, False])
def test_cancel_after_verification_keeps_only_verified_claims_when_partial_answers_are_allowed(world, allow_partial):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    holder = {}

    def cancel_during_answer(kind, user):
        if kind == "answer_generation":
            world.agent.runs.request_cancel(holder["run_id"], context().actor)

    world.llm.on_call = cancel_during_answer
    run = world.agent.create_run(context(), "교육혁신 사업 예산은?",
                                 answer_options={"allow_partial": allow_partial})
    holder["run_id"] = run.run_id
    finished = world.agent.execute(run.run_id, "test-runtime")
    assert (finished.status.value, finished.stop_reason.value) == ("cancelled", "cancelled")
    assert world.llm.kinds()[-1] == "answer_generation"  # no model call after the cancel (8.5)
    answer = stored_answer(world, run.run_id)
    if allow_partial:
        assert answer["stop_reason"] == "cancelled" and answer["claims"]
        assert all(claim["support"] == "supported" for claim in answer["claims"])
    else:
        assert answer is None


def test_cancel_before_any_verified_result_gives_no_answer_and_no_not_found(world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    holder = {}
    world.llm.on_call = lambda kind, user: kind == "assist" and world.agent.runs.request_cancel(
        holder["run_id"], context().actor)
    run = world.agent.create_run(context(), "교육혁신 사업 예산은?", answer_options={"allow_partial": True})
    holder["run_id"] = run.run_id
    finished = world.agent.execute(run.run_id, "test-runtime")
    assert finished.status.value == "cancelled" and stored_answer(world, run.run_id) is None  # case 31
    assert {goal_["verdict"] for goal_ in ledger(world, run.run_id)["goals"]} != {"not_found"}
    assert world.llm.kinds() == ["goal_analysis", "assist"]


class Crash(BaseException):
    """A process death: not an `Exception`, so nothing in the runtime handles it."""


def test_resume_after_a_crash_applies_the_saved_tool_result_without_calling_the_tool_again(world, caplog):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    # The wall-time limit counts from the run start, the downtime included; leave room for the lease expiry.
    world.agent.deps.settings = AgentSettings(limits=default_limits().model_copy(
        update={"max_wall_time_ms": 3_600_000}))
    executor = world.agent.deps.executor
    searches = []
    original_search, original_save = executor.search.search, executor.runs.save_tool_result
    executor.search.search = lambda *args, **kwargs: searches.append(1) or original_search(*args, **kwargs)

    def save_then_crash(run_id, result, token):
        original_save(run_id, result, token)
        raise Crash()

    executor.runs.save_tool_result = save_then_crash
    run = world.agent.create_run(context(), "교육혁신 사업 예산은?")
    with pytest.raises(Crash):
        world.agent.execute(run.run_id, "runtime-1")
    executor.runs.save_tool_result = original_save
    data = ledger(world, run.run_id)
    assert [action["status"] for action in data["actions"] if action["tool"] == "search"] == ["running"]
    assert world.agent.runs.claim_next("runtime-2", world.agent.deps.settings.lease_ttl) is None  # lease alive
    world.clock.advance(minutes=10)
    with caplog.at_level(logging.INFO, logger="indexer.agent.service"):
        assert world.agent.work_once("runtime-2")
    finished = world.agent.runs.get_run(run.run_id)
    assert finished.status.value == "completed" and stored_answer(world, run.run_id)["answer_status"] == "answered"
    logged = written(caplog.records)  # the run-worker shows what it ran
    assert {line["message"] for line in logged if line.get("run_id") == run.run_id} >= {"run started", "run ended"}
    assert any(line["message"] == "run ended" and line["fields"]["status"] == "completed" for line in logged)
    assert len(searches) == 1  # the saved result was applied; the tool did not run again
    actions = ledger(world, run.run_id)["actions"]
    assert [action["status"] for action in actions if action["tool"] == "search"] == ["succeeded"]


def test_an_action_whose_result_was_lost_is_failed_and_retried_never_completed_from_nothing(world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    world.agent.deps.settings = AgentSettings(limits=default_limits().model_copy(
        update={"max_wall_time_ms": 3_600_000}))
    executor = world.agent.deps.executor
    original = executor.search.search

    def crash_once(*args, **kwargs):
        executor.search.search = original
        raise Crash()

    executor.search.search = crash_once
    run = world.agent.create_run(context(), "교육혁신 사업 예산은?")
    with pytest.raises(Crash):
        world.agent.execute(run.run_id, "runtime-1")
    world.clock.advance(minutes=10)
    assert world.agent.work_once("runtime-2")
    actions = [action for action in ledger(world, run.run_id)["actions"] if action["tool"] == "search"]
    assert [(action["rule_id"], action["status"], action["attempt_count"]) for action in actions] == [
        ("tool.ranked_search", "succeeded", 2)]  # failed on resume, then the same action retried (8.3)
    assert stored_answer(world, run.run_id)["answer_status"] == "answered"


def test_stored_answers_are_re_exposed_without_claims_of_documents_that_became_inaccessible(world):
    a = publish(world, "가 사업 예산은 1,000원이다.")
    b = publish(world, "나 사업 예산은 2,000원이다.", name="b.docx")
    world.llm.analysis = {"goals": [goal("가 사업 예산", terms="가 사업 예산", ref="g1"),
                                    goal("나 사업 예산", terms="나 사업 예산", ref="g2")]}
    world.llm.stance = lambda requirement, text: "supports" if requirement[0] in text else "irrelevant"
    run = ask(world, "가 사업과 나 사업 예산은?")
    stored = stored_answer(world, run.run_id)
    assert stored["answer_status"] == "answered" and len(stored["claims"]) == 2
    world.ingestion.control.cancel(context(), a)
    view = world.agent.view(context(), run.run_id)["answer"]
    assert len(view["claims"]) == 1 and "2,000" in view["body"] and "1,000" not in view["body"]
    assert [citation["number"] for citation in view["citations"]] == [1] and "[2]" not in view["body"]
    assert view["answer_status"] == "answered"  # the stored judgment, not a new one (9.5 rule 7)
    assert "dependency_document_ids" not in view["claims"][0]
    assert a not in json.dumps(view)
    assert stored_answer(world, run.run_id) == stored  # the stored answer is unchanged
    world.ingestion.control.cancel(context(), b)
    assert world.agent.view(context(), run.run_id)["answer"] is None  # nothing safely separable is left
    assert world.agent.view(context(OTHER), run.run_id)["answer"] is None


def test_a_removed_required_claim_reopens_the_search_and_is_never_answered(world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    world.llm.answer = lambda user: "예산은 9,999원이다.[1]"  # a number no evidence holds
    run = ask(world, "교육혁신 사업 예산은?")
    answer = stored_answer(world, run.run_id)
    assert answer["answer_status"] != "answered" and answer["claims"] == []  # case 30
    data = ledger(world, run.run_id)
    assert any(entry["change"] == "reopened" for entry in data["goals"][0]["history"])
    statuses = [event.data["status"] for event in world.agent.runs.list_events(run.run_id)
                if event.event == "run.status"]
    assert statuses.index("answering") < len(statuses) - 1 - statuses[::-1].index("running")


def test_results_of_one_action_serve_two_requirements_judged_separately(world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업", ref="g1"),
                                    goal("교육혁신 사업 연도", terms="교육혁신 사업", ref="g2")]}
    run = ask(world, "교육혁신 사업의 예산과 연도는?")
    data = ledger(world, run.run_id)
    searches = [action for action in data["actions"] if action["tool"] == "search"]
    assert len(searches) == 1 and len(searches[0]["check_ids"]) == 2  # case 27
    requirement_ids = {entry["requirement_id"] for item in data["evidence"] for entry in item["assessments"]}
    assert requirement_ids == {"R1", "R2"}


def test_a_prerequisite_goal_output_feeds_the_following_search(world):
    publish(world, "예산 증가가 가장 큰 사업 코드는 7021이다.", "사업 7021의 추진 배경은 교육 격차 해소이다.")
    world.llm.analysis = {"goals": [
        goal("예산 증가가 가장 큰 사업 코드", ref="g1"),
        goal("추진 배경", ref="g2", depends_on=["g1"], terms="추진 배경",
             inputs=[{"from_goal": "g1", "output_field": "values", "input_field": "terms"}])]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "예산이 가장 많이 증가한 사업의 추진 배경은?")
    queries = [action["input"]["query"] for action in ledger(world, run.run_id)["actions"]
               if action["tool"] == "search"]
    assert len(queries) == 2 and "7021" in queries[1] and "7021" not in queries[0]  # case 21


def test_absence_proof_uses_the_whole_exact_scan_and_a_refuting_case(world):
    publish(world, "보안 점검 결과 이상 없음.", "사업 ZX-9 는 2025년에 종료되었다.")
    exact_terms = [{"target": "identifier", "value": "QQ-777"}]
    world.llm.analysis = {"goals": [goal("QQ-777 사업이 없음", "absence_proof", exact_terms=exact_terms)]}
    world.llm.stance = lambda requirement, text: "irrelevant"
    absent = ask(world, "QQ-777 사업은 없는가?")
    data = ledger(world, absent.run_id)
    assert checks(data)["exact_match_scan"] == ["completed"]
    empty = [item for item in data["evidence"] if item["evidence_ref"]["kind"] == "check_result"]
    assert len(empty) == 1 and empty[0]["assessments"][0]["judged_by"] == "code"
    assert data["requirements"][0]["status"] == "satisfied"

    world.llm.analysis = {"goals": [goal("ZX-9 사업이 없음", "absence_proof",
                                         exact_terms=[{"target": "identifier", "value": "ZX-9"}])]}
    world.llm.stance = lambda requirement, text: "refutes" if "ZX-9" in text else "irrelevant"
    refuted = ask(world, "ZX-9 사업은 없는가?")
    data = ledger(world, refuted.run_id)  # case 25: a verified refuting case settles the absence claim
    assert data["requirements"][0]["status"] == "satisfied" and data["requirements"][0]["counter_evidence_ids"]


def test_pages_of_an_exact_scan_are_continued_until_the_whole_range_is_checked(request):
    settings = AgentSettings(exact_limit=1)
    world = agent_world(request, "memory", settings=settings)
    publish(world, "식별자 KX-1 첫 언급.", "다른 문단.", "식별자 KX-1 두 번째 언급.")
    world.llm.analysis = {"goals": [goal("KX-1 언급 목록", "enumeration",
                                         exact_terms=[{"target": "identifier", "value": "KX-1"}])]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "KX-1 언급을 모두 찾아줘")
    data = ledger(world, run.run_id)
    rules = [action["rule_id"] for action in data["actions"] if action["tool"] == "search"]
    assert rules[0] == "tool.exact_search" and "common.continue_page" in rules  # case 26
    [scan] = [check for check in data["checks"] if check["check_type"] == "exact_match_scan"]
    assert scan["state"] == "completed" and scan["performed"]["exhaustive"]
    assert scan["performed"]["unprocessed_ranges"] == []


def test_exhausted_limits_stop_the_run_without_turning_goals_into_findings(request):
    limits = default_limits().model_copy(update={"max_tool_calls": 0})
    world = agent_world(request, "memory", settings=AgentSettings(limits=limits))
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산")]}
    run = ask(world, "교육혁신 사업 예산은?")
    assert (run.status.value, run.stop_reason.value) == ("completed", "limit_exhausted")
    answer = stored_answer(world, run.run_id)
    assert answer["answer_status"] == "indeterminate" and answer["goals"][0]["verdict"] == "insufficient"


def test_failed_goal_analysis_fails_the_run_without_an_answer(world):
    world.llm.fail = {"goal_analysis"}
    run = ask(world, "질문")
    assert (run.status.value, run.stop_reason.value) == ("failed", "internal_error")
    assert stored_answer(world, run.run_id) is None


def test_out_of_scope_request_is_answered_as_such_without_any_search(world):
    publish(world, BUDGET)
    world.llm.analysis = {"goals": [goal("날씨 예보", "out_of_scope")]}
    run = ask(world, "내일 날씨는?")
    answer = stored_answer(world, run.run_id)
    assert answer["answer_status"] == "out_of_scope"
    assert not [action for action in ledger(world, run.run_id)["actions"] if action["tool"] != "internal"]


def test_requested_scope_without_access_runs_on_the_remaining_documents(world):
    mine = publish(world, BUDGET)
    theirs = publish(world, BUDGET, name="o.docx", actor=OTHER, allow_duplicate=True)
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산")]}
    run = ask(world, "교육혁신 사업 예산은?", requested_scope={"document_ids": [mine, theirs]})
    answer = stored_answer(world, run.run_id)
    assert answer["answer_status"] == "answered" and theirs not in json.dumps(answer)  # case 8
    ranges = ledger(world, run.run_id)["requirements"][0]["relevant_source"]["ranges"]
    assert ranges == [{"document_id": mine}]


def test_the_answer_keeps_its_time_when_exploration_runs_long(world):
    """Exploration stops before the wall-time limit (`answer_reserve_seconds`), so the goals it settled are still
    answered when another goal is left unresolved: a partial answer, never none at all."""
    from datetime import timedelta

    publish(world, BUDGET)
    world.upload(budget_xlsx(), name="budget.xlsx")
    world.run()
    deps = world.agent.deps
    real_clock, offset = deps.clock, {"value": timedelta(0)}
    deps.clock = lambda: real_clock() + offset["value"]
    execute = deps.executor.execute

    def slow_query(call, scope, token):  # the query takes 150 of the run's 180 seconds
        if call.tool == "query":
            offset["value"] += timedelta(seconds=150)
        return execute(call, scope, token)

    deps.executor.execute = slow_query
    world.llm.analysis = {"goals": [goal("교육혁신 사업 예산", ref="g1", terms="교육혁신 사업 예산"),
                                    goal("금액 합계", "aggregation", ref="g2", terms="예산 금액", structured=True)]}
    world.llm.stance = lambda requirement, text: "supports" if "교육혁신" in requirement and "1,200" in text \
        else "irrelevant"
    world.llm.proposals = lambda user: sql_proposal(user, 'select sum("금액(원)") as "합계" from t1')
    run = ask(world, "교육혁신 사업 예산과 예산 금액 합계는?")
    answer = stored_answer(world, run.run_id)
    assert answer["stop_reason"] == "limit_exhausted"
    assert answer["answer_status"] == "partial" and any("1,200" in claim["text"] for claim in answer["claims"])
