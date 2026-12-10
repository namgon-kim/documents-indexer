"""The six tools and the common executor (contract 6.1–6.9; plan A-01–A-03, A-14) over the real stores, search
and security services on memory and PostgreSQL. Each call is made inside a leased run so results are saved."""
import json
from decimal import Decimal

import pytest
from indexer.contract.agent import EvidenceItem
from indexer.contract.tools import ToolCall, ToolName, ToolOutcome, ToolResult
from indexer.contract.values import TypedValue
from indexer.element_types.bundle import element_ref
from indexer.tools import RunScope, build_model_view, parse_input
from indexer.tools.common import ToolFailure, make_evidence
from pydantic import ValidationError

from tests.support.agent import agent_world
from tests.support.contract_suite import implementations
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import OTHER, context, docx_bytes, use_mode
from tests.support.security import forget_assessments

world = implementations(memory=lambda request: agent_world(request, "memory"),
                        postgres=lambda request: agent_world(request, "postgres"))
BUDGET = "2024년 교육혁신 사업 예산은 1,200원이다."


class Runner:
    """A leased run to call tools in."""

    def __init__(self, world, question="교육혁신 사업 예산은 1,200원인가?", actor=None):
        self.world = world
        self.context = context(actor) if actor else context()
        self.run = world.agent.create_run(self.context, question)
        self.token = world.agent.runs.acquire_lease(self.run.run_id, "t", world.agent.deps.settings.lease_ttl
                                                    ).fencing_token
        self.evidence: dict[str, EvidenceItem] = {}
        self.calls = 0

    def scope(self, **changes) -> RunScope:
        values = {"run_id": self.run.run_id, "snapshot_id": self.run.snapshot_id, "request_context": self.context,
                  "question": self.run.request.question, "evidence": self.evidence.get,
                  "tool_result": lambda call_id: self.world.agent.runs.get_tool_result(self.run.run_id, call_id)}
        return RunScope(**(values | changes))

    def call(self, tool: str, data: dict, **changes):
        self.calls += 1
        call = ToolCall.model_validate({
            "tool_call_id": f"T{self.calls}", "run_id": self.run.run_id, "tool": tool,
            "snapshot_id": changes.pop("snapshot_id", self.run.snapshot_id),
            "request_context": changes.pop("request_context", self.context).to_contract(),
            "input": data, "deadline_ms": 10_000})
        executed = self.world.agent.deps.executor.execute(call, self.scope(**changes), self.token)
        stored = self.world.agent.runs.get_tool_result(self.run.run_id, call.tool_call_id)
        assert stored == executed.result.to_contract()  # every result is saved immutably (6.1)
        return executed


def publish(world, *paragraphs, name="a.docx", actor=None, **options) -> str:
    document_id = world.upload(docx_bytes(*paragraphs), name=name, **({"actor": actor} if actor else {}),
                               **options).document_id
    world.run()
    return document_id


def test_only_the_six_tools_exist_and_inputs_follow_their_contracts():
    assert {tool.value for tool in ToolName} == {"search", "read", "query", "lookup_entity", "get_relations",
                                                  "calculate"}  # case 40
    for tool, data in (("summarize", {}), ("search", {"mode": "ranked"}), ("read", {"mode": "view"}),
                       ("query", {"operation": "sum"}), ("calculate", {"operation": "sum", "operands": []})):
        with pytest.raises(ToolFailure) as caught:
            parse_input(tool, data)
        assert caught.value.error.code == "TOOL_INPUT_INVALID"


def test_tool_result_rules_never_turn_failures_into_empty_results():
    performed = {"method": "ranked_search", "exhaustive": False, "conditions": [], "target_ranges": [],
                 "completed_ranges": [], "unprocessed_ranges": [], "continuation": {"has_more": False,
                                                                                    "next_cursor": None}}
    base = {"tool_call_id": "T1", "tool": "search", "performed": performed, "elapsed_ms": 1}
    with pytest.raises(ValidationError):
        ToolResult.model_validate({**base, "outcome": "error"})  # an error carries its error
    with pytest.raises(ValidationError):
        ToolResult.model_validate({**base, "outcome": "empty", "output": {}, "performed": {
            **performed, "unprocessed_ranges": [{"document_id": "d"}]}})  # empty means nothing left unchecked
    with pytest.raises(ValidationError):
        ToolResult.model_validate({**base, "outcome": "unsupported", "error": {
            "code": "CAPABILITY_UNAVAILABLE", "category": "unsupported", "message": "x", "retryable": False},
            "performed": {**performed, "completed_ranges": [{"document_id": "d"}]}})


def test_ranked_search_returns_candidates_with_a_model_view_free_of_internal_details(world):
    document_id = publish(world, BUDGET)
    runner = Runner(world)
    executed = runner.call("search", {"mode": "ranked", "query": "교육혁신 사업 예산", "limit": 5})
    result = executed.result
    assert result.outcome == ToolOutcome.OK and result.performed.method.value == "ranked_search"
    assert result.performed.exhaustive is False  # ranked search is never a whole-range check (6.3)
    assert result.performed.target_ranges[0].document_id == document_id
    view = build_model_view(result, [(f"E{index + 1}", item) for index, item in enumerate(executed.items)], 24_000)
    text = json.dumps(view.to_contract(), ensure_ascii=False)
    assert view.items[0].item_ref == "E1" and "교육혁신" in view.items[0].content["excerpt"]
    for internal in ("native_extraction", "route", "provider", "docx", "attempt_id"):
        assert internal not in text  # 6.2: no route, provider or source format
    small = build_model_view(result, [("E1", executed.items[0])] * 5, 700)
    assert small.truncated and len(small.items) < 5


def test_exact_match_is_whole_range_only_on_the_last_page(world):
    publish(world, "식별자 KX-1 첫 언급.", "식별자 KX-1 두 번째 언급.")
    runner = Runner(world)
    condition = {"target": "identifier", "values": ["KX-1"], "normalization": ["unicode_nfc", "case_fold"],
                 "match": "exact"}
    first = runner.call("search", {"mode": "exact_match", "exact_conditions": [condition], "limit": 1}).result
    assert first.outcome == ToolOutcome.OK and first.performed.continuation.has_more
    assert first.performed.exhaustive is False
    cursor = first.performed.continuation.next_cursor
    last = runner.call("search", {"mode": "exact_match", "exact_conditions": [condition], "limit": 1,
                                  "cursor": cursor}).result
    assert last.performed.exhaustive and not last.performed.continuation.has_more
    none = runner.call("search", {"mode": "exact_match", "exact_conditions": [
        {**condition, "values": ["ZZ-404"]}], "limit": 5}).result
    assert none.outcome == ToolOutcome.EMPTY and none.performed.exhaustive  # a verified empty set


def test_direct_references_of_inaccessible_or_missing_elements_give_the_same_not_found(world):
    other = publish(world, BUDGET, actor=OTHER, name="o.docx")
    element = world.stores.models.list_elements(other, 1, element_type="text").items[0]
    runner = Runner(world)
    denied = runner.call("read", {"mode": "view", "element_ref": element_ref(element).to_contract()}).result
    missing_ref = {**element_ref(element).to_contract(), "element_id": "el_missing"}
    missing = runner.call("read", {"mode": "view", "element_ref": missing_ref}).result
    assert denied.outcome == missing.outcome == ToolOutcome.ERROR
    assert denied.error.to_contract() == missing.error.to_contract()
    assert denied.error.code == "EVIDENCE_NOT_FOUND" and denied.error.details is None


def test_the_run_snapshot_and_context_cannot_change_per_call(world):
    publish(world, BUDGET)
    runner = Runner(world)
    result = runner.call("search", {"mode": "ranked", "query": "예산", "limit": 3},
                         request_context=context(OTHER)).result
    assert result.outcome == ToolOutcome.ERROR and result.error.code == "INTERNAL_ERROR"


def test_read_view_and_code_scan_of_a_confirmed_range(world):
    document_id = publish(world, BUDGET, "다른 문단입니다.")
    text = world.stores.models.list_elements(document_id, 1, element_type="text").items[0]
    runner = Runner(world)
    view = runner.call("read", {"mode": "view", "element_ref": element_ref(text).to_contract(),
                                "context": {"before": 0, "after": 1}})
    assert view.result.outcome == ToolOutcome.OK and view.result.performed.method.value == "content_read"
    assert view.result.output["capabilities"]["element_ref"]["element_id"] == text.element_id
    assert [item.context_only for item in view.items] == [False, True]
    assert [value.raw for value in view.items[0].evidence.values] == ["2024", "1,200"]  # numbers with their form
    scan = runner.call("read", {"mode": "scan", "scan_scope": [{"document_id": document_id}],
                                "scan_conditions": [{"target": "text", "values": ["교육혁신"],
                                                     "normalization": ["unicode_nfc"], "match": "substring"}]})
    assert scan.result.outcome == ToolOutcome.OK and scan.result.performed.method.value == "range_scan"
    assert scan.result.performed.exhaustive and len(scan.items) == 1
    value = runner.call("read", {"mode": "scan", "scan_scope": [element_ref(text).to_contract()],
                                 "scan_conditions": [{"field": "금액", "operator": "eq", "value": {
                                     "raw": "1", "value": "1", "value_type": "integer"}}]})
    assert value.result.outcome == ToolOutcome.UNSUPPORTED  # value conditions need structured values


def test_entities_are_unsupported_and_relations_answer_from_the_structural_layer(world):
    document_id = publish(world, BUDGET)
    runner = Runner(world)
    lookup = runner.call("lookup_entity", {"mode": "resolve", "name": "교육혁신"}).result
    assert lookup.outcome == ToolOutcome.UNSUPPORTED and lookup.error.code == "CAPABILITY_UNAVAILABLE"
    assert not lookup.performed.completed_ranges and not lookup.performed.exhaustive
    entity_only = runner.call("get_relations", {"from": {"document_id": document_id}, "layers": ["entity"],
                                                "direction": "both"}).result
    assert entity_only.outcome == ToolOutcome.UNSUPPORTED
    structural = runner.call("get_relations", {"from": {"document_id": document_id}, "direction": "both"}).result
    assert structural.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY)
    assert structural.performed.method.value == "relation_lookup"


def test_query_runs_sql_on_a_dataset_and_reports_whole_range_execution(world):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    [table] = [item for item in world.stores.models.list_elements(document_id, 1, element_type="table").items
               if item.extension and item.extension.data.get("representation") == "dataset"]
    runner = Runner(world)
    target = element_ref(table).to_contract()

    def query(sql):
        return runner.call("query", {"tables": [{"alias": "t1", "target": target}], "sql": sql,
                                     "interpretation": "test"})

    total = query('select sum("금액(원)") as total from t1')  # the declared total row is not in the view
    assert total.result.outcome == ToolOutcome.OK and total.result.performed.exhaustive
    [item] = total.items
    assert item.evidence.kind == "query_result" and item.evidence.values[0].value == Decimal(520)
    assert item.evidence.query_plan_hash == total.result.output["query_hash"]
    assert total.result.output["columns"][0]["unit"] == "원"
    assert "table_context" not in item.content  # a confirmed unit needs no context
    assert {assess.evidence_kind.value for assess in item.assess} >= {"table_value"}  # the result view is checked
    rows = query('select "부서", "품목", _hidden from t1 order by _row')
    assert rows.result.output["row_count"] == 5 and rows.result.output["lineage"]["level"] == "row"
    assert [row[2]["value"] for row in rows.result.output["rows"]] == [False, False, False, False, True]
    missing = query('select sum("없음") from t1')
    assert missing.result.outcome == ToolOutcome.ERROR and missing.result.error.code == "SQL_INVALID"
    files = query("select * from read_csv('/etc/hosts')")
    assert files.result.outcome == ToolOutcome.ERROR and files.result.error.code == "SQL_NOT_ALLOWED"
    unordered = query('select "부서" from t1')
    assert unordered.result.outcome == ToolOutcome.ERROR and unordered.result.error.code == "SQL_NOT_ALLOWED"


def _evidence(runner, evidence_id, document_id, value: TypedValue) -> None:
    ref = make_evidence(kind="element", document_ids=[document_id], element_ref={
        "document_id": document_id, "generation": 1, "element_id": f"el_{evidence_id}", "element_type": "text"},
        snapshot_id=runner.run.snapshot_id, source_locations=[{
            "document_id": document_id, "source_unit_id": "su1", "unit_kind": "page", "page_number": 1}],
        excerpt=value.raw, values=[value], provenance={"origin": "source", "confidence": None},
        quality_status="accepted")
    runner.evidence[evidence_id] = EvidenceItem(evidence_id=evidence_id, evidence_ref=ref, assessments=[])


def test_calculate_takes_values_only_from_their_sources_and_keeps_every_source_document(world):
    a = publish(world, "가 예산 1.2천원.")
    b = publish(world, "나 예산 300원.", name="b.docx")
    runner = Runner(world, question="가와 나 예산의 합과 12.5% 비율은?")
    _evidence(runner, "E1", a, TypedValue(raw="1.2", value=Decimal("1.2"), value_type="decimal", unit="원",
                                          scale=Decimal(1000), unit_state="confirmed"))
    _evidence(runner, "E2", b, TypedValue(raw="300", value=Decimal(300), value_type="decimal", unit="원",
                                          unit_state="confirmed"))
    operands = [{"source": {"evidence_id": "E1"}}, {"source": {"evidence_id": "E2"}}]
    total = runner.call("calculate", {"operation": "sum", "operands": operands})
    output = total.result.output
    assert output["result"]["value"] == "1500.0" and output["result"]["unit"] == "원"  # scale applied once
    assert output["evidence"]["kind"] == "calculation" and output["evidence"]["document_ids"] == sorted([a, b])
    assert len(output["evidence"]["inputs"]) == 2  # case 29: every source is traceable
    wrong = runner.call("calculate", {"operation": "sum", "operands": [
        {"source": {"evidence_id": "E1"}, "value": {"raw": "999", "value": "999", "value_type": "decimal"}},
        operands[1]]}).result
    assert wrong.outcome == ToolOutcome.ERROR and wrong.error.code == "OPERAND_SOURCE_INVALID"  # case 28
    invented = runner.call("calculate", {"operation": "multiply", "operands": [
        operands[0], {"source": {"question_literal": "37"}}]}).result
    assert invented.error.code == "OPERAND_SOURCE_INVALID"
    ratio = runner.call("calculate", {"operation": "multiply", "operands": [
        operands[1], {"source": {"question_literal": "12.5%"}}]}).result
    assert ratio.output["result"]["value"] == "37.500"  # 12.5% is the ratio 0.125, applied once
    mixed = runner.call("calculate", {"operation": "add", "operands": [
        operands[1], {"source": {"question_literal": "12.5%"}}]}).result
    assert mixed.error.code == "UNIT_MISMATCH"
    _evidence(runner, "E3", b, TypedValue(raw="7", value=Decimal(7), value_type="decimal", unit_state="unconfirmed"))
    unconfirmed = runner.call("calculate", {"operation": "add", "operands": [
        operands[1], {"source": {"evidence_id": "E3"}}]}).result
    assert unconfirmed.output["result"]["unit_state"] == "unconfirmed"  # never a confirmed sum (case 34)
    world.ingestion.control.cancel(context(), b)  # case 9: a derived result of an inaccessible document
    hidden = runner.call("calculate", {"operation": "sum", "operands": operands})
    assert hidden.result.outcome == ToolOutcome.PARTIAL and hidden.items == []
    assert b not in json.dumps(hidden.result.to_contract())


def test_content_that_fails_the_pre_provision_check_leaves_no_trace(world):
    document_id = publish(world, BUDGET)
    use_mode(world.stores, "content")  # checks before provision are the content mode's (3.13 #51)
    forget_assessments(world, document_id)  # so the candidate content is checked by a query-time assessment
    runner = Runner(world)
    world.assessor.marker = "교육혁신"  # which finds it sensitive
    executed = runner.call("search", {"mode": "ranked", "query": "교육혁신 사업 예산", "limit": 5})
    # #61: the query-time result keeps the document's approval: only that content is not provided — judged item by
    # item, so the document's other content still is (review N02) — and the call is not a normal completion (6.9
    # step 10)
    assert executed.result.outcome == ToolOutcome.PARTIAL
    assert all("교육혁신" not in str(item.content) for item in executed.items)
    assert "교육혁신" not in str(executed.result.output["hits"]["items"])
    assert world.stores.security.get_state(document_id).approval_state == "not_required"


def test_a_table_card_brings_the_unit_evidence_around_the_table_before_sql(world):
    """A unit outside the cell and the column's own header is not confirmed; the card carries what the agent judges
    it from: the caption, upper headers and the text just around the table (reference context)."""
    table = [["구분", "금액", "비중"], ["A", "10", "40"], ["B", "15", "60"]]
    document_id = world.upload(docx_bytes("사업별 매출 현황", "(단위: 억원)", table=table)).document_id
    world.run()
    [element] = [item for item in world.stores.models.list_elements(document_id, 1, element_type="table").items
                 if item.extension and item.extension.data.get("representation") == "dataset"]
    runner = Runner(world)
    [card] = world.agent.deps.executor.table_cards(runner.scope(), [element_ref(element)], "A 금액")
    assert card["context"] == {"nearby": [{"position": "before", "text": "사업별 매출 현황"},
                                          {"position": "before", "text": "(단위: 억원)"}]}
    amounts = {column["name"]: column.get("unit_state") for column in card["columns"]}
    assert amounts["금액"] == "unconfirmed" and amounts["비중"] == "unconfirmed"

    # the result of numbers of no unit keeps that text as its source for the answer, checked with the result view
    target = element_ref(element).to_contract()
    total = runner.call("query", {"tables": [{"alias": "t1", "target": target}],
                                  "sql": 'select sum("금액") as total from t1', "interpretation": "금액 합계"})
    assert total.result.outcome == ToolOutcome.OK
    [item] = total.items
    assert item.content["table_context"] == [{
        "alias": "t1", "caption": None, "headers": [], "linked": [],
        "nearby": [{"text": "사업별 매출 현황", "position": "before"},
                   {"text": "(단위: 억원)", "position": "before"}],
        "cell_notes": [], "cell_notes_scope": "values_read", "cell_notes_complete": True}]
    # #61: the context the result shows is checked by the items of the elements it comes from
    shown = [assess.content for assess in item.assess if assess.evidence_kind.value == "body_text"]
    assert any("(단위: 억원)" in str(value) for value in shown)


def test_footnote_marks_of_the_values_read_come_with_cards_and_results(world):
    """A mark on a value (`10*`) is a fact of the cell; what it means is in the footnote, which comes along. A
    result gives the marks of the values of the rows and columns it read, or, when its lineage names no rows, the
    table's marks as such."""
    from indexer.contract.query import TableQuery
    from indexer.tools.query import query_check_items
    table = [["구분", "금액", "인원"], ["A", "10*", "3"], ["B", "15", "4†"], ["C", "20", "5"]]
    document_id = world.upload(docx_bytes("사업별 현황", table=table)).document_id
    world.run()
    [element] = [item for item in world.stores.models.list_elements(document_id, 1, element_type="table").items
                 if item.extension and item.extension.data.get("representation") == "dataset"]
    runner = Runner(world)
    executor = world.agent.deps.executor
    [card] = executor.table_cards(runner.scope(), [element_ref(element)], "A 금액")
    assert card["cell_notes"] == ["*", "†"] and "cell_notes_complete" not in card
    target = element_ref(element).to_contract()

    def query(sql):
        data = {"tables": [{"alias": "t1", "target": target}], "sql": sql, "interpretation": "test"}
        called = runner.call("query", data)
        assert called.result.outcome == ToolOutcome.OK
        [item] = called.items  # the stored result rebuilds the same check items, its context included
        assert query_check_items(executor.models, executor.datasets, TableQuery.model_validate(data),
                                 called.result.output) == item.assess
        [context] = item.content["table_context"]
        return context

    marked = query('select "구분", "금액" from t1 where "구분" = \'A\' order by _row')
    assert (marked["cell_notes"], marked["cell_notes_scope"]) == (["*"], "values_read")
    other_column = query('select "금액" from t1 where "구분" = \'B\' order by _row')  # 인원's † is not read
    assert other_column["cell_notes"] == []
    whole = query('select distinct "구분", "금액" from t1 where "구분" = \'B\' order by 1')  # table lineage
    assert (whole["cell_notes"], whole["cell_notes_scope"]) == (["*", "†"], "table")


def _two_header_docx() -> bytes:
    """구분 | 매출액(억원) over 국내 · 해외, both header rows repeated (declared) and the upper one merged (a cross
    table of periods would put the upper header in its column-head values, which `row_headers` give)."""
    import io

    from docx import Document
    from docx.oxml import OxmlElement
    document = Document()
    document.add_paragraph("현황")
    rows = [["구분", "매출액(억원)", ""], ["", "국내", "해외"], ["A", "10", "11"], ["B", "15", "16"]]
    grid = document.add_table(rows=len(rows), cols=3)
    for row_index, row in enumerate(rows):
        for column, value in enumerate(row):
            grid.cell(row_index, column).text = value
    grid.cell(0, 1).merge(grid.cell(0, 2))
    grid.cell(0, 0).merge(grid.cell(1, 0))
    for row in grid.rows[:2]:
        row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_a_result_gives_the_upper_headers_of_the_columns_it_names(world):
    document_id = world.upload(_two_header_docx()).document_id
    world.run()
    [element] = [item for item in world.stores.models.list_elements(document_id, 1, element_type="table").items
                 if item.extension and item.extension.data.get("representation") == "dataset"]
    runner = Runner(world)
    [card] = world.agent.deps.executor.table_cards(runner.scope(), [element_ref(element)], "A")
    names = [column["name"] for column in card["columns"]]
    amount = next(name for name in names if "국내" in name)
    called = runner.call("query", {"tables": [{"alias": "t1", "target": element_ref(element).to_contract()}],
                                   "sql": f'select sum("{amount}") as total from t1', "interpretation": "test"})
    [context] = called.items[0].content["table_context"]
    assert context["headers"] == [{"column": amount, "header_path": ["매출액(억원)", "국내"]}]
    assert called.result.output["columns"][0]["unit_state"] == "unconfirmed"  # the upper header's unit
