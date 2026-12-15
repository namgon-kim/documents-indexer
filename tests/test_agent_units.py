"""Agent rules as pure functions over hand-built ledgers and answers (contract 7.2–7.4, 8.4, 9.2, 9.4, 9.5; plan
A-04–A-08, A-11). End-to-end behaviour is in `test_agent_runs`."""
from datetime import UTC, datetime

import pytest
from indexer.agent import assist, markdown
from indexer.agent.answer import build_body, verify_text
from indexer.agent.answer_status import decide
from indexer.agent.check_registry import PlannedGoal, checks_for
from indexer.agent.citation_text import (
    UNVERIFIED,
    citation_numbers,
    parse_citation,
    render_citations,
    split_units,
)
from indexer.agent.goal_analysis import AnalysisInvalid, physical_pdf_pages, validate
from indexer.agent.judgment import goal_verdict, requirement_status
from indexer.agent.ledger import InvalidTransition, Ledger
from indexer.agent.redaction import redact
from indexer.agent.selector import select
from indexer.agent.settings import AgentSettings
from indexer.contract.agent import (
    CheckParameters,
    CheckState,
    GoalType,
    GoalVerdict,
    RequirementCoverage,
    RequirementStatus,
    Stance,
)
from indexer.contract.answer import Answer, AnswerStatus, ClaimSupport
from indexer.contract.enums import CheckType
from indexer.contract.runs import AnswerOptions, RequestedScope, RunRequest
from indexer.contract.values import Completeness, CoverageGapReason
from indexer.tools.common import make_evidence

from tests.support.ingestion import context

COMPLETE = Completeness(state="complete", reasons=[])
PARTIAL = Completeness(state="partial", reasons=[CoverageGapReason.METHOD_INCOMPLETE])


def evidence_ref(document_id="d1", text="가 사업 예산은 1,000원이다.", values=None, kind="element"):
    fields = {"element_ref": {"document_id": document_id, "generation": 1, "element_id": f"el_{text[:3]}",
                              "element_type": "text"}} if kind == "element" else {
        "run_id": "r1", "tool_call_id": "T9", "query_plan_hash": "sha256:" + "1" * 64}
    return make_evidence(kind=kind, document_ids=[document_id], snapshot_id="s1",
                         source_locations=[{"document_id": document_id, "source_unit_id": "u1",
                                            "unit_kind": "page", "page_number": 1}],
                         excerpt=text, values=values or [], provenance={"origin": "source", "confidence": None},
                         quality_status="accepted", **fields)


def ledger_with(goal_type=GoalType.LOOKUP, strictness="standard", checks=(CheckType.RANKED_SEARCH,)):
    ledger = Ledger.empty("r1", "s1")
    goal = ledger.add_goal(parent=None, goal_type=goal_type, required=True, statement="예산", conditions=[],
                           depends_on=[], change="registered")
    requirement = ledger.add_requirement(goal.goal_id, "예산", strictness)
    for check_type in checks:
        ledger.add_check(requirement.requirement_id, check_type, CheckParameters(terms=["예산"]))
    return ledger, goal, requirement


def complete(ledger, requirement_id, coverage=None):
    for check in ledger.checks_of(requirement_id):
        if check.state != CheckState.COMPLETED:  # the checks performed call T1 (results come from it)
            ledger.update_check(check.check_id, state=CheckState.RUNNING)
            ledger.update_check(check.check_id, state=CheckState.COMPLETED, tool_call_ids=["T1"])
    axis = coverage or COMPLETE
    return ledger.update_requirement(requirement_id, coverage=RequirementCoverage(
        scope=axis, source_processing=axis, execution=axis))


# --- citations and claims (ported citation rules, 9.4) --------------------------------------------------------


def test_citation_markers_keep_the_ported_rules():
    assert parse_citation("2-4") == [2, 3, 4] and parse_citation("1, 3") == [1, 3]
    assert parse_citation("x") is None and parse_citation("0") is None and parse_citation("1-200") is None
    assert citation_numbers("- [ ] 할 일 [x] 완료 문장[1][2-3]") == [1, 2, 3]  # checkboxes stay text
    assert render_citations("문장 [1] [5]", 1) == f"문장 [1] {UNVERIFIED}"  # old display only (9.3)


def test_answer_text_splits_into_claims_whose_spans_cover_every_fact():
    text = "가 사업 예산은 1,000원이다.[1] 나 사업은 2024년에 시작했다.[2]\n- 목록 항목[1]\n|구분|값|\n|---|---|\n|가|1,000|[1]"
    units = split_units(markdown.normalize(text))  # a table written right after a list item is set off
    text = markdown.normalize(text)
    assert [unit.text for unit in units] == ["가 사업 예산은 1,000원이다.[1]", "나 사업은 2024년에 시작했다.[2]",
                                             "목록 항목[1]", "|구분|값|", "|---|---|", "|가|1,000 [1] |"]  # no list marker
    assert [unit.formatting for unit in units] == [False, False, False, True, True, False]  # header = labels
    assert units[-1].statement == "구분: 가, 값: 1,000 [1]"  # the row is read with them
    for unit in units:
        assert text[unit.start:unit.end] == unit.text


def test_claims_are_verified_by_code_against_the_cited_evidence():
    ledger, _, requirement = ledger_with()
    first, _ = ledger.add_evidence(evidence_ref(text="가 사업 예산은 1,000원이다."), "T1")
    other, _ = ledger.add_evidence(evidence_ref("d2", text="나 사업은 2024년에 시작했다."), "T1")
    context_only, _ = ledger.add_evidence(evidence_ref("d3", text="참고 문단"), "T1")
    ledger.assess(first.evidence_id, requirement.requirement_id, Stance.SUPPORTS, "model")
    ledger.assess(other.evidence_id, requirement.requirement_id, Stance.SUPPORTS, "model")
    ledger.assess(context_only.evidence_id, requirement.requirement_id, Stance.CONTEXT, "code")
    mapping = {1: first.evidence_id, 2: other.evidence_id, 3: context_only.evidence_id}
    valid = set(ledger.evidence)
    text = ("가 사업 예산은 1,000원이다.[1]\n예산은 3,000원이다.[1]\n근거 없는 문장이다.\n나 사업은 2024년에 시작했다.[2]\n"
            "참고할 내용이다.[3]\n없는 근거다.[7]")
    draft = verify_text(text, mapping, ledger, valid)
    assert [item.support for item in draft.verified] == [
        ClaimSupport.SUPPORTED, ClaimSupport.UNSUPPORTED, ClaimSupport.UNSUPPORTED, ClaimSupport.SUPPORTED,
        ClaimSupport.UNVERIFIABLE, ClaimSupport.UNSUPPORTED]
    body, claims, numbered = build_body(draft)
    assert body == "가 사업 예산은 1,000원이다.[1]\n나 사업은 2024년에 시작했다.[2]"
    assert [claim.citation_numbers for claim in claims] == [[1], [2]]
    for claim in claims:
        assert body[claim.body_spans[0].start:claim.body_spans[0].end] == claim.text
    assert [evidence_id for _, evidence_id in numbered] == [first.evidence_id, other.evidence_id]
    assert claims[1].dependency_document_ids == ["d2"]
    conflict, _ = ledger.add_evidence(evidence_ref("d4", text="가 사업 예산은 1,000원이 아니다."), "T1")
    ledger.assess(conflict.evidence_id, requirement.requirement_id, Stance.REFUTES, "model")
    both = verify_text("가 사업 예산은 1,000원이다.[1][2]", {1: first.evidence_id, 2: conflict.evidence_id},
                       ledger, set(ledger.evidence))
    assert both.verified[0].support == ClaimSupport.CONFLICTING


# --- answer status (9.2) --------------------------------------------------------------------------------------


def claim(goal_id="G1", support="supported", number=1, start=0, end=5, text="문장[1]."):
    return {"claim_id": f"K{number}", "text": text, "goal_id": goal_id, "citation_numbers": [number],
            "dependency_document_ids": ["d1"], "dependency_evidence_ids": ["E1"], "support": support,
            "body_spans": [{"start": start, "end": end}]}


@pytest.mark.parametrize("verdicts,supports,expected", [
    (["satisfied"], ["supported"], AnswerStatus.ANSWERED),
    (["satisfied"], [], AnswerStatus.INDETERMINATE),  # no returned claim: never answered (9.2)
    (["ambiguous", "conflicting"], [], AnswerStatus.AMBIGUOUS),  # ambiguity first
    (["conflicting"], [], AnswerStatus.CONFLICTING),
    (["satisfied", "insufficient"], ["supported"], AnswerStatus.PARTIAL),
    (["not_found", "not_found"], [], AnswerStatus.NOT_FOUND),
    (["not_found", "insufficient"], [], AnswerStatus.INDETERMINATE),
    (["out_of_scope"], [], AnswerStatus.OUT_OF_SCOPE),
])
def test_answer_status_follows_the_9_2_order(verdicts, supports, expected):
    ledger = Ledger.empty("r1", "s1")
    for index, verdict in enumerate(verdicts):
        goal_type = GoalType.OUT_OF_SCOPE if verdict == "out_of_scope" else GoalType.LOOKUP
        goal = ledger.add_goal(parent=None, goal_type=goal_type, required=True, statement=f"g{index}",
                               conditions=[], depends_on=[], change="registered")
        ledger.update_goal(goal.goal_id, verdict=GoalVerdict(verdict))
    claims = [Answer.model_fields["claims"].annotation.__args__[0].model_validate(claim(support=item))
              for item in supports]
    assert decide(ledger, claims) == expected


# --- requirement status and goal verdict (7.2, 7.3) -----------------------------------------------------------


def test_requirement_status_and_goal_verdict_tables():
    ledger, goal, requirement = ledger_with(checks=())
    assert requirement_status(ledger, requirement, set()) == RequirementStatus.UNCONFIRMED  # no check registered
    assert goal_verdict(ledger, goal, set(), settled=True) == GoalVerdict.INSUFFICIENT

    ledger, goal, requirement = ledger_with(GoalType.AGGREGATION, "strict", (CheckType.STRUCTURED_QUERY,))
    item, _ = ledger.add_evidence(evidence_ref(kind="query_result"), "T1")
    ledger.assess(item.evidence_id, requirement.requirement_id, Stance.SUPPORTS, "code")
    requirement = complete(ledger, requirement.requirement_id, PARTIAL)
    assert requirement_status(ledger, requirement, {item.evidence_id}) == RequirementStatus.PARTIAL  # case 22/23
    requirement = complete(ledger, requirement.requirement_id)
    assert requirement_status(ledger, requirement, {item.evidence_id}) == RequirementStatus.SATISFIED
    assert requirement_status(ledger, requirement, set()) == RequirementStatus.UNCONFIRMED  # invalid evidence

    ledger, goal, requirement = ledger_with()
    requirement = complete(ledger, requirement.requirement_id)
    ledger.update_requirement(requirement.requirement_id, status=RequirementStatus.UNCONFIRMED)
    assert goal_verdict(ledger, goal, set(), settled=True) == GoalVerdict.NOT_FOUND  # rule 6
    ledger.update_requirement(requirement.requirement_id, coverage=RequirementCoverage(
        scope=COMPLETE, source_processing=PARTIAL, execution=COMPLETE))
    assert goal_verdict(ledger, goal, set(), settled=True) == GoalVerdict.INSUFFICIENT  # source not complete

    ledger, goal, requirement = ledger_with(GoalType.ABSENCE_PROOF, "strict", (CheckType.RANKED_SEARCH,))
    requirement = complete(ledger, requirement.requirement_id)
    assert requirement_status(ledger, requirement, set()) == RequirementStatus.UNCONFIRMED
    assert goal_verdict(ledger, goal, set(), settled=True) == GoalVerdict.INSUFFICIENT  # never a general not found


def test_check_transitions_and_required_goals_follow_the_contract():
    ledger, goal, requirement = ledger_with()
    [check] = ledger.checks_of(requirement.requirement_id)
    with pytest.raises(InvalidTransition):
        ledger.update_check(check.check_id, state=CheckState.COMPLETED)  # pending → completed is not a 7.4 edge
    with pytest.raises(InvalidTransition):
        ledger.update_goal(goal.goal_id, required=False)  # a required goal is never downgraded


# --- selection (8.4) ------------------------------------------------------------------------------------------


def request():
    return RunRequest(run_id="r1", question="예산은?", requested_scope=RequestedScope(published_only=True),
                      answer_options=AnswerOptions(allow_partial=False, output_format=None),
                      request_context=context(), created_at=datetime(2026, 1, 1, tzinfo=UTC))


def test_selection_is_deterministic_and_resolves_the_scope_first():
    ledger, _, requirement = ledger_with(checks=(CheckType.SCOPE_RESOLUTION, CheckType.EXACT_MATCH_SCAN,
                                                    CheckType.RANKED_SEARCH))
    settings = AgentSettings()
    first = select(ledger, request(), settings, set())
    assert [item.rule_id for item in first.actions] == ["common.resolve_prerequisite"]
    scope = ledger.checks_of(requirement.requirement_id, CheckType.SCOPE_RESOLUTION)[0]
    ledger.update_check(scope.check_id, state=CheckState.RUNNING)
    ledger.update_check(scope.check_id, state=CheckState.COMPLETED)
    exact = ledger.checks_of(requirement.requirement_id, CheckType.EXACT_MATCH_SCAN)[0]
    ledger.checks[exact.check_id] = exact.model_copy(update={"parameters": CheckParameters(conditions=[
        '{"target":"identifier","values":["A-1"],"normalization":["unicode_nfc"],"match":"exact"}'])})
    second = select(ledger, request(), settings, set())
    assert [item.rule_id for item in second.actions] == ["tool.exact_search", "tool.ranked_search"]
    assert [item.fingerprint for item in select(ledger, request(), settings, set()).actions] == [
        item.fingerprint for item in second.actions]
    excluded = select(ledger, request(), settings, {"d9"})  # a changed range is another action (7.6)
    assert excluded.actions[0].fingerprint != second.actions[0].fingerprint


# --- assist validation (8.4; cases 20, 22) ---------------------------------------------------------------------


def test_assist_responses_are_validated_by_code():
    ledger, _, requirement = ledger_with(GoalType.AGGREGATION, "strict",
                                            (CheckType.TARGET_IDENTIFICATION, CheckType.STRUCTURED_QUERY))
    table, _ = ledger.add_evidence(evidence_ref(text="금액(원) 열이 있는 표"), "T1")
    query_check = ledger.checks_of(requirement.requirement_id, CheckType.STRUCTURED_QUERY)[0]
    limits = AgentSettings().limits
    plan = assist.build(ledger, "candidate_judgment", "합계는?", [requirement.requirement_id],
                        {table.evidence_id: [requirement.requirement_id]}, [query_check.check_id],
                        {table.evidence_id}, limits, 10_000)
    target = table.evidence_ref.element_ref.to_contract()
    response = assist.parse({
        "judgments": [{"evidence_id": table.evidence_id, "requirement_id": requirement.requirement_id,
                       "stance": "supports", "reason": "the table"},
                      {"evidence_id": "E99", "requirement_id": requirement.requirement_id, "stance": "supports",
                       "reason": "invented"}],
        "proposed_actions": [
            {"check_id": query_check.check_id, "tool": "query",
             "input": {"tables": [{"alias": "t1", "target": target}], "sql": 'select sum("금액(원)") from t1',
                       "interpretation": "금액 합계"}},
            {"check_id": query_check.check_id, "tool": "query",
             "input": {"tables": [{"alias": "t1", "target": {**target, "element_id": "el_unknown"}}],
                       "sql": "select count(*) from t1", "interpretation": "건수"}},
            {"check_id": "C99", "tool": "search", "input": {"mode": "ranked", "query": "x", "limit": 3}},
            {"check_id": query_check.check_id, "tool": "read", "input": {"mode": "view", "element_ref": target}}],
        "proposed_requirements": [], "proposed_terms": [],
        "plan_changes": {"reason": "new branch", "affected_goal_ids": [], "requirements": [], "checks": [],
                         "goals": [{"parent": None, "goal_type": "lookup", "statement": "unrelated"}]}},
        plan, ledger, {table.evidence_id})
    assert [item.evidence_id for item in response.judgments] == [table.evidence_id]
    assert len(response.proposed_actions) == 1 and "sum" in response.proposed_actions[0].input["sql"]
    assert response.plan_changes is None  # a goal not tied to the existing goals (case 20)
    assert assist.parse({"judgments": [], "plan_changes": {
        "reason": "x", "affected_goal_ids": [], "requirements": [{"goal_id": "G1", "status": "satisfied"}],
        "checks": [], "goals": []}}, plan, ledger, set()) is None  # a model that sets states is dropped
    assert assist.parse({"judgments": "not a list"}, plan, ledger, set()) is None


# --- registration and goal analysis (7.2, structure 7.5) -------------------------------------------------------


def planned(goal_type, **fields):
    return PlannedGoal(ref="g1", parent=None, goal_type=goal_type, required=True, statement="s", conditions=[],
                       depends_on=[], search_terms=["s"], **fields)


def test_registration_table_decides_the_required_methods():
    assert checks_for(planned(GoalType.OUT_OF_SCOPE), []) == []
    assert [kind for kind, _ in checks_for(planned(GoalType.LOOKUP), [])] == [
        CheckType.SCOPE_RESOLUTION, CheckType.RANKED_SEARCH]
    assert [kind for kind, _ in checks_for(planned(GoalType.AGGREGATION, structured=True), [])] == [
        CheckType.SCOPE_RESOLUTION, CheckType.TARGET_IDENTIFICATION, CheckType.STRUCTURED_QUERY]
    goals = validate({"goals": [{"ref": "g1", "goal_type": "absence_proof", "statement": "A-1 없음",
                                 "exact_terms": [{"target": "identifier", "value": "A-1"}]}]}, "A-1 은 없나?", [], 4)
    assert [kind for kind, _ in checks_for(goals[0], [])] == [
        CheckType.SCOPE_RESOLUTION, CheckType.EXACT_MATCH_SCAN, CheckType.RANKED_SEARCH]


def test_goal_analysis_is_validated_by_code():
    goals = validate({"goals": [
        {"ref": "g1", "goal_type": "lookup", "required": False, "statement": "예산",
         "conditions": [{"kind": "period", "value": "2024년", "origin": "user_explicit"},
                        {"kind": "unit", "value": "천원", "origin": "user_explicit"}],
         "exact_terms": [{"target": "name", "value": "없는 이름"}]}]}, "2024년 예산은?", [], 4)
    [goal] = goals
    assert goal.required is True  # a top-level goal is always required
    assert [(item["value"], item["origin"]) for item in goal.conditions] == [
        ("2024년", "user_explicit"), ("천원", "inferred")]
    assert goal.exact_terms == []  # exact names come from the question only
    with pytest.raises(AnalysisInvalid):
        validate({"goals": [{"ref": "a", "goal_type": "lookup", "statement": "x", "depends_on": ["b"]},
                            {"ref": "b", "goal_type": "lookup", "statement": "y", "depends_on": ["a"]}]}, "q", [], 4)
    with pytest.raises(AnalysisInvalid):
        validate({"goals": [{"ref": "a", "goal_type": "guess", "statement": "x"}]}, "q", [], 4)
    # A described "calculation" on a goal with nothing to combine is dropped; on a goal with operands it fails.
    [table] = validate({"goals": [{"ref": "a", "goal_type": "aggregation", "statement": "x", "structured": True,
                                   "calculation": "코드별 사람 수 집계"}]}, "q", [], 4)
    assert table.calculation is None and table.structured
    with pytest.raises(AnalysisInvalid):
        validate({"goals": [{"ref": "a", "goal_type": "lookup", "statement": "x"},
                            {"ref": "b", "goal_type": "comparison", "statement": "y", "depends_on": ["a"],
                             "calculation": "비교"}]}, "q", [], 4)
    chain = [{"ref": f"g{index}", "goal_type": "lookup", "statement": "x",
              "depends_on": [f"g{index - 1}"] if index else []} for index in range(3)]
    with pytest.raises(AnalysisInvalid):
        validate({"goals": chain}, "q", [], 2)  # deeper than max_logical_depth


def test_physical_pdf_page_references_are_ported():
    assert physical_pdf_pages("PDF 3쪽과 5쪽 내용") == [3, 5]
    assert physical_pdf_pages("PDF 문서의 page 7") == [7]
    assert physical_pdf_pages("인쇄된 PDF 3쪽") == []


def test_a_table_row_is_a_statement_with_its_column_labels():
    from indexer.agent.citation_text import split_units

    units = split_units("합계는 3명이다. [1]\n\n| 분위 | 인원 |\n|---|---:|\n| 0 | 2명 [1] |\n| 1 | 1명 [1] |\n\n끝.")
    assert [unit.formatting for unit in units] == [False, True, True, False, False, False]
    assert [unit.statement for unit in units if unit.header] == ["분위: 0, 인원: 2명 [1]", "분위: 1, 인원: 1명 [1]"]
    assert units[-1].statement == "끝."  # a line after the table is no longer a row of it


# --- re-exposure (9.5) -----------------------------------------------------------------------------------------


def answer(claims, body, citations):
    return Answer.model_validate({
        "run_id": "r1", "answer_status": "answered", "body": body, "claims": claims,
        "citations": [{"citation_id": f"r1:{number}", "number": number, "evidence_ref": evidence_ref(
            document_id).to_contract(), "display": {"document_title": None, "location_label": "1쪽"},
            "region_image_available": False} for number, document_id in citations],
        "goals": [{"goal_id": "G1", "statement": "s", "verdict": "satisfied", "missing": []},
                  {"goal_id": "G2", "statement": "t", "verdict": "satisfied", "missing": []}],
        "coverage": [], "clarifications": [], "stop_reason": "goals_resolved", "snapshot_id": "s1",
        "completed_at": "2026-01-01T00:00:00Z"})


def test_re_exposure_removes_dependent_claims_and_renumbers_or_gives_nothing():
    body = "가는 1이다.[1]\n나는 2이다.[2]"
    stored = answer([{**claim("G1", text="가는 1이다.[1]", end=10), "dependency_document_ids": ["d1"]},
                     {**claim("G2", number=2, text="나는 2이다.[2]", start=11, end=21),
                      "dependency_document_ids": ["d2"]}], body, [(1, "d1"), (2, "d2")])
    assert redact(stored, lambda docs: True) is stored  # nothing restricted: unchanged
    view = redact(stored, lambda docs: "d1" not in docs)
    assert view.body == "나는 2이다.[1]" and [item.number for item in view.citations] == [1]
    assert view.claims[0].citation_numbers == [1] and view.claims[0].body_spans[0].end == len(view.body)
    assert [goal.goal_id for goal in view.goals] == ["G2"] and view.answer_status == AnswerStatus.ANSWERED
    assert redact(stored, lambda docs: False) is None  # no claim left
    overlapping = answer([{**claim("G1", text="가는 1이다.[1]", end=12)},
                          {**claim("G2", number=2, text="나는 2이다.[2]", start=10, end=21),
                           "dependency_document_ids": ["d2"]}], body, [(1, "d1"), (2, "d2")])
    assert redact(overlapping, lambda docs: "d2" not in docs) is None  # spans overlap: not separable
    leaking = answer([{**claim("G1", text="가는 1이다.[1]", end=10), "dependency_document_ids": ["d1"]},
                      {**claim("G2", number=2, text="나는 2이다.[2]", start=11, end=21),
                       "citation_numbers": [2], "dependency_document_ids": ["d2"]}],
                     "가는 1이다.[1]\n나는 2이다.[2][1]", [(1, "d1"), (2, "d2")])
    assert redact(leaking, lambda docs: "d1" not in docs) is None  # a removed number would stay in the body
