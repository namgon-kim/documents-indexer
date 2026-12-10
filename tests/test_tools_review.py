"""Tool review R01, R02, R08–R11, R13, R14 (contract 4.9 pre-provision check, 6.1, 6.3–6.5, 6.8, 6.9; plan A-01,
A-08): the check covers exactly what a tool provides, query ranges, partial channels, exact scan ranges, the query
unit rules in a scan, question constants, rehydrated results and the call deadline. Memory and PostgreSQL."""
import json
from dataclasses import replace
from decimal import Decimal

from indexer.contract.tools import ToolCall, ToolOutcome
from indexer.contract.values import TypedValue
from indexer.element_types.bundle import element_ref

from tests.support.agent import agent_world
from tests.support.contract_suite import implementations
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import content_world, context, pdf_bytes
from tests.support.security import checked_by_table, forget_assessments
from tests.test_tools import Runner, _evidence, publish

# the checks of what a tool provides are the element-level (`content`) assessment mode's (3.13 #51)
world = implementations(memory=content_world(lambda request: agent_world(request, "memory")),
                        postgres=content_world(lambda request: agent_world(request, "postgres")))
KX = {"target": "identifier", "values": ["KX-1"], "normalization": ["unicode_nfc"], "match": "exact"}


def _assessed(item) -> str:
    """Every value the item's pre-provision check covers, as one text."""
    parts = []
    for assess in item.assess:
        content = assess.content or {}
        parts.append(content.get("text") or "")
        parts += [str(cell[4]) for cell in content.get("cells") or ()]  # `security.elements.TableCell` rows
    return "\n".join(parts)


def _covered(text: str, item) -> bool:
    assessed = _assessed(item)
    return all(token in assessed for token in text.split())


def _dataset_table(world, document_id):
    return next(item for item in world.stores.models.list_elements(document_id, 1, element_type="table").items
                if item.extension and item.extension.data.get("representation") == "dataset")


def _budget(world) -> str:
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    return document_id


# --- R01: search provides only checked content ---------------------------------------------------------------


def test_ranked_search_excerpt_is_the_checked_content(world):
    publish(world, "교육혁신 사업 예산은 1,200원이다.")  # the docx carries the heading 제목 above the paragraph
    runner = Runner(world)
    executed = runner.call("search", {"mode": "ranked", "query": "교육혁신 사업 예산", "limit": 5})
    assert executed.items
    for item in executed.items:
        assert _covered(item.content["excerpt"], item) and _covered(item.evidence.excerpt, item)
    for hit in executed.result.output["hits"]["items"]:  # the saved output holds the same checked excerpt
        assert hit["excerpt"] in [item.content["excerpt"] for item in executed.items]


def test_dataset_exact_match_is_checked_by_the_table_items(world):
    document_id = _budget(world)
    runner = Runner(world)
    executed = runner.call("search", {"mode": "exact_match", "limit": 5, "result_unit": "occurrence",
                                      "exact_conditions": [{"target": "name", "values": ["소모품"],
                                                            "normalization": ["unicode_nfc"], "match": "exact"}]})
    [item] = executed.items
    assert item.content["occurrence_count"] == 1
    # #61: the occurrence is derived from the table's content, which its check items cover
    assert checked_by_table(world, document_id, item, _dataset_table(world, document_id))


# --- R08: a partial channel keeps its results --------------------------------------------------------------


def _docx_with_image(text: str) -> bytes:
    """A docx whose body holds `text` and one picture (its text is never extracted: `may_contain = unknown`)."""
    import base64
    import io

    from docx import Document as DocxDocument
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    document = DocxDocument()
    document.add_paragraph(text)
    document.add_picture(io.BytesIO(png))
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_partial_exact_channel_keeps_confirmed_hits(world):
    world.upload(_docx_with_image("장비 점검 기록"), name="photo.docx")
    world.run()  # the picture's text was never extracted: the exact channel is `partial`
    runner = Runner(world)
    executed = runner.call("search", {"mode": "exact_match", "limit": 5, "exact_conditions": [
        {"target": "text", "values": ["장비"], "normalization": ["unicode_nfc"], "match": "token"}]})
    result = executed.result
    assert result.outcome == ToolOutcome.PARTIAL and executed.items
    assert result.performed.unprocessed_ranges and not result.performed.exhaustive


# --- R02: query checks its input ranges and records them ---------------------------------------------------


def _sql(table, sql: str) -> dict:
    return {"tables": [{"alias": "t1", "target": element_ref(table).to_contract()}], "sql": sql,
            "interpretation": "test"}


def test_query_checks_what_it_provides_and_records_the_cells_it_read(world):
    document_id = _budget(world)
    table = _dataset_table(world, document_id)
    runner = Runner(world)
    executed = runner.call("query", _sql(table, 'select sum("금액(원)") as total from t1 where "부서" = \'영업\''))
    result = executed.result
    assert result.outcome == ToolOutcome.OK
    output = result.output
    assert [ref.to_contract() for ref in result.performed.completed_ranges] == output["checked_ranges"]
    [item] = executed.items
    # #61: the result is checked by what it depends on, the table's check items (the same items as its search
    # hit), never by an item of the result view
    from indexer.security.elements import element_check_items
    assert item.assess == element_check_items(_dataset_table(world, document_id))
    assert all(entry.content is None for entry in item.assess)  # recorded hashes: no query-time content to judge
    inputs = [ref.element_ref.to_contract() for ref in item.evidence.inputs]
    assert inputs == output["source_ranges"]  # the evidence names the rows the result depends on
    assert output["lineage"]["level"] == "group" and output["source_ranges"][0]["range"]["kind"] == "row_range"


# --- R09: a scan covers exactly the requested range ----------------------------------------------------------


def test_scan_reads_only_the_requested_pages(world):
    document_id = world.upload(pdf_bytes("KX-1 on page one", "nothing here", "KX-1 on page three"),
                               name="p.pdf").document_id
    world.run()
    units = sorted(world.stores.models.list_source_units(document_id, 1), key=lambda unit: unit.ordinal)
    first = units[0]
    location = {"document_id": document_id, "source_unit_id": first.source_unit_id, "unit_kind": "page",
                "page_number": 1}
    runner = Runner(world)
    scope = [{"document_id": document_id, "source_locations": [location]}]
    executed = runner.call("read", {"mode": "scan", "scan_scope": scope, "scan_conditions": [KX]})
    assert executed.result.output["total_count"] == 1
    assert [ref.to_contract() for ref in executed.result.performed.completed_ranges] == scope


def test_scan_of_a_char_span_reads_only_that_span(world):
    document_id = publish(world, "앞부분 KX-1 뒤부분")
    text = world.stores.models.list_elements(document_id, 1, element_type="text").items[0]
    start = text.text.index("뒤")
    ref = {**element_ref(text).to_contract(), "range": {"kind": "char_span",
                                                        "char_span": {"start": start, "end": len(text.text)}}}
    runner = Runner(world)
    executed = runner.call("read", {"mode": "scan", "scan_scope": [ref], "scan_conditions": [KX]})
    assert executed.result.outcome == ToolOutcome.EMPTY
    assert [item.to_contract() for item in executed.result.performed.completed_ranges] == [ref]


def test_scan_of_an_unsupported_range_is_not_recorded_as_completed(world):
    document_id = publish(world, "앞부분 KX-1 뒤부분")
    text = world.stores.models.list_elements(document_id, 1, element_type="text").items[0]
    ref = {**element_ref(text).to_contract(), "range": {"kind": "cell_range", "cell_range": {
        "start_row": 0, "start_col": 0, "end_row": 0, "end_col": 0}}}
    runner = Runner(world)
    result = runner.call("read", {"mode": "scan", "scan_scope": [ref], "scan_conditions": [KX]}).result
    assert result.outcome == ToolOutcome.UNSUPPORTED and not result.performed.completed_ranges


# --- R10: a value scan follows the query unit rules ------------------------------------------------------------


def test_value_scan_rejects_a_value_of_another_unit(world):
    document_id = _budget(world)
    table = _dataset_table(world, document_id)
    runner = Runner(world)
    percent = {"raw": "50%", "value": "0.5", "value_type": "percent", "unit": "%", "unit_state": "confirmed"}
    scan = runner.call("read", {"mode": "scan", "scan_scope": [element_ref(table).to_contract()],
                                "scan_conditions": [{"field": "금액(원)", "operator": "gt", "value": percent}]}).result
    assert scan.outcome == ToolOutcome.ERROR and scan.error.code == "TOOL_INPUT_INVALID"
    won = {"raw": "60", "value": "60", "value_type": "integer", "unit": "원", "unit_state": "confirmed"}
    matched = runner.call("read", {"mode": "scan", "scan_scope": [element_ref(table).to_contract()],
                                   "scan_conditions": [{"field": "금액(원)", "operator": "gt", "value": won}]})
    assert matched.result.outcome == ToolOutcome.OK
    [item] = matched.items
    assert checked_by_table(world, document_id, item, table)  # the matched cells are the table's content


# --- R11: question constants are whole tokens with their unit ------------------------------------------------


def test_question_literals_match_whole_numbers_with_their_unit(world):
    document_id = publish(world, "예산 300원.")
    runner = Runner(world, question="2026년 예산 300원에 12.5%를 곱하면?")
    _evidence(runner, "E1", document_id, TypedValue(raw="300", value=Decimal(300), value_type="decimal",
                                                    unit="원", unit_state="confirmed"))
    base = {"source": {"evidence_id": "E1"}}
    for literal in ("26", "202", "2026", "-12.5%", "300달러"):
        result = runner.call("calculate", {"operation": "multiply", "operands": [
            base, {"source": {"question_literal": literal}}]}).result
        assert result.outcome == ToolOutcome.ERROR and result.error.code == "OPERAND_SOURCE_INVALID", literal
    for literal in ("12.5%", "2026년"):
        result = runner.call("calculate", {"operation": "multiply", "operands": [
            base, {"source": {"question_literal": literal}}]}).result
        assert result.outcome == ToolOutcome.OK, literal
    dollars = runner.call("calculate", {"operation": "sum", "operands": [
        {"source": {"evidence_id": "E1"}, "value": {"raw": "300", "value": "300", "value_type": "decimal",
                                                    "unit": "달러", "unit_state": "confirmed"}}]}).result
    assert dollars.outcome == ToolOutcome.ERROR and dollars.error.code == "OPERAND_SOURCE_INVALID"


# --- R13: a rehydrated result is the usable result now ----------------------------------------------------------


def test_rehydrated_result_reflects_items_dropped_now(world):
    document_id = publish(world, "식별자 KX-1 언급.")
    runner = Runner(world)
    data = {"mode": "ranked", "query": "식별자 KX-1", "limit": 5}
    executed = runner.call("search", data)
    assert executed.result.outcome == ToolOutcome.OK and executed.items
    stored = world.agent.runs.get_tool_result(runner.run.run_id, executed.result.tool_call_id)
    world.ingestion.control.cancel(context(), document_id)
    again = world.agent.deps.executor.rehydrate("search", data, stored, runner.scope())
    assert again.items == []
    assert again.result.outcome == ToolOutcome.PARTIAL and again.result.output["hits"]["items"] == []
    assert document_id not in again.result.model_dump_json()
    assert world.agent.runs.get_tool_result(runner.run.run_id, executed.result.tool_call_id) == stored


# --- R14: the call deadline is enforced ------------------------------------------------------------------------


def test_a_call_past_its_deadline_fails_with_deadline_exceeded(world):
    publish(world, "식별자 KX-1 언급.")
    runner = Runner(world)
    executor = world.agent.deps.executor
    ticks = iter([0.0, 5.0, 5.0, 5.0, 5.0, 5.0])
    original = executor.monotonic
    executor.monotonic = lambda: next(ticks, 5.0)
    try:
        call = ToolCall.model_validate({
            "tool_call_id": "TD", "run_id": runner.run.run_id, "tool": "search",
            "snapshot_id": runner.run.snapshot_id, "request_context": runner.context.to_contract(),
            "input": {"mode": "ranked", "query": "식별자 KX-1", "limit": 5}, "deadline_ms": 1000})
        executed = executor.execute(call, runner.scope(), runner.token)
    finally:
        executor.monotonic = original
    result = executed.result
    assert result.outcome == ToolOutcome.ERROR and result.error.code == "DEADLINE_EXCEEDED"
    assert executed.items == [] and not result.performed.completed_ranges


def test_only_kinds_the_file_cannot_hold_are_marked_absent(tmp_path):
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.local import absent_kinds

    from tests.support.ingestion import docx_bytes
    plain, picture, text = tmp_path / "a.docx", tmp_path / "b.docx", tmp_path / "c.txt"
    plain.write_bytes(docx_bytes("본문"))
    picture.write_bytes(_docx_with_image("본문"))
    text.write_text("본문", encoding="utf-8")
    assert {"image_text", "image_content", "form_value"} <= set(absent_kinds(plain, DocumentFormat.DOCX))
    assert not {"image_text", "image_content"} & set(absent_kinds(picture, DocumentFormat.DOCX))
    assert "image_text" in absent_kinds(text, DocumentFormat.TXT)
    assert absent_kinds(tmp_path / "missing.docx", DocumentFormat.DOCX) == []  # unreadable: nothing decided


# --- Round 2 -------------------------------------------------------------------------------------------------

BUDGET = "2024년 교육혁신 사업 예산은 1,200원이다."
ZZ = {"target": "identifier", "values": ["ZZ-404"], "normalization": ["unicode_nfc"], "match": "exact"}


def test_an_empty_scan_checks_the_content_it_concluded_about(world):  # R20
    document_id = publish(world, BUDGET)
    forget_assessments(world, document_id)  # so the scanned content is checked by a query-time assessment
    runner = Runner(world)
    world.assessor.marker = "교육혁신"  # which finds it sensitive
    result = runner.call("read", {"mode": "scan", "scan_scope": [{"document_id": document_id}],
                                  "scan_conditions": [ZZ]}).result
    assert not (result.outcome == ToolOutcome.EMPTY or result.performed.exhaustive)


def _request_only_restriction(world, monkeypatch):
    """Every check is `incomplete` (as under a request-only policy restriction, 6.9)."""
    security = world.agent.deps.executor.security
    original = security.ensure_assessed

    def incomplete(*args, **kwargs):
        check = original(*args, **kwargs)
        return replace(check, statuses=tuple("incomplete" for _ in check.statuses))
    monkeypatch.setattr(security, "ensure_assessed", incomplete)


def test_an_empty_exact_search_checks_the_content_it_concluded_about(world, monkeypatch):  # R20 in search
    document_id = publish(world, BUDGET)
    runner = Runner(world)
    _request_only_restriction(world, monkeypatch)
    result = runner.call("search", {"mode": "exact_match", "exact_conditions": [ZZ], "limit": 5}).result
    assert result.outcome == ToolOutcome.PARTIAL and not result.performed.exhaustive
    assert document_id in {item.document_id for item in result.performed.unprocessed_ranges}
    assert document_id not in {item.document_id for item in result.performed.completed_ranges}


def test_an_empty_scan_under_an_unchecked_input_is_not_a_verified_empty_set(world, monkeypatch):  # R20
    document_id = publish(world, BUDGET)
    runner = Runner(world)
    _request_only_restriction(world, monkeypatch)
    scope = [{"document_id": document_id}]
    result = runner.call("read", {"mode": "scan", "scan_scope": scope, "scan_conditions": [ZZ]}).result
    assert result.outcome == ToolOutcome.PARTIAL and not result.performed.exhaustive
    assert [item.to_contract() for item in result.performed.unprocessed_ranges] == scope


def test_a_rehydrated_result_whose_items_cannot_be_rebuilt_is_partial(world, monkeypatch):  # R13-1
    publish(world, "식별자 KX-1 언급.")
    runner = Runner(world)
    data = {"mode": "ranked", "query": "식별자 KX-1", "limit": 5}
    executed = runner.call("search", data)
    assert executed.result.outcome == ToolOutcome.OK and executed.items
    stored = world.agent.runs.get_tool_result(runner.run.run_id, executed.result.tool_call_id)
    executor = world.agent.deps.executor
    monkeypatch.setattr(executor.models, "get_element", lambda *args: None)  # the stored element is gone
    again = executor.rehydrate("search", data, stored, runner.scope())
    assert again.items == [] and again.result.outcome == ToolOutcome.PARTIAL
    gone = {ref.element_id for ref in again.result.performed.unprocessed_ranges if hasattr(ref, "element_id")}
    assert executed.items[0].evidence.element_ref.element_id in gone


def test_a_rehydrated_query_whose_dataset_is_gone_is_partial(world, monkeypatch):  # R13-1 for query
    table = _dataset_table(world, _budget(world))
    runner = Runner(world)
    data = _sql(table, "select count(*) from t1")
    executed = runner.call("query", data)
    stored = world.agent.runs.get_tool_result(runner.run.run_id, executed.result.tool_call_id)
    executor = world.agent.deps.executor
    monkeypatch.setattr(executor.datasets, "dataset", lambda *args: None)
    again = executor.rehydrate("query", data, stored, runner.scope())
    assert again.items == [] and again.result.outcome == ToolOutcome.PARTIAL


def test_the_deadline_stops_the_tool_while_it_runs(world, monkeypatch):  # R14-1
    from indexer.tools import read as read_tool

    document_id = publish(world, *[f"문단 {index}" for index in range(10)])
    runner = Runner(world)
    executor = world.agent.deps.executor
    now = [0.0]
    calls = []
    evaluate = read_tool._evaluate

    def counted(*args, **kwargs):
        calls.append(1)
        now[0] = 10.0  # the deadline passes during the first evaluation
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(read_tool, "_evaluate", counted)
    monkeypatch.setattr(executor, "monotonic", lambda: now[0])
    call = ToolCall.model_validate({
        "tool_call_id": "TD", "run_id": runner.run.run_id, "tool": "read", "snapshot_id": runner.run.snapshot_id,
        "request_context": runner.context.to_contract(), "deadline_ms": 1000,
        "input": {"mode": "scan", "scan_scope": [{"document_id": document_id}], "scan_conditions": [ZZ]}})
    result = executor.execute(call, runner.scope(), runner.token).result
    assert result.outcome == ToolOutcome.ERROR and result.error.code == "DEADLINE_EXCEEDED"
    assert len(calls) == 1  # the scan stopped at the deadline instead of finishing late


def test_stored_query_check_items_are_the_first_runs(world):  # R12-1
    from indexer.contract.query import TableQuery
    from indexer.datasets.access import shared_access
    from indexer.tools.query import query_check_items

    table = _dataset_table(world, _budget(world))
    runner = Runner(world)
    data = _sql(table, 'select "부서", sum("금액(원)") as total from t1 group by 1 order by 1')
    executed = runner.call("query", data)
    rebuilt = query_check_items(world.stores.models, shared_access(world.stores), TableQuery.model_validate(data),
                                executed.result.output)
    assert [item.content_hash for item in rebuilt] == [item.content_hash for item in executed.items[0].assess]


# --- Round 3: the call deadline reaches the bounded operations (R14-1) ----------------------------------------


def test_the_call_deadline_reaches_postgresql_as_a_statement_timeout(pg_dsn):
    import time

    import pytest
    from indexer.deadline import call_deadline
    from indexer.store.db import Database
    from indexer.store.errors import StoreError

    db = Database.from_url(pg_dsn, max_size=1)
    try:
        with db.transaction() as conn:
            assert conn.execute("SHOW statement_timeout").fetchone()[0] == "0"  # outside a call: as before
        with call_deadline(5.0), db.transaction() as conn:
            shown = conn.execute("SHOW statement_timeout").fetchone()[0]
        assert shown.endswith("ms") and 0 < int(shown[:-2]) <= 5000 or shown in ("5s", "4s")
        started = time.monotonic()
        with pytest.raises(StoreError) as caught, call_deadline(0.3), db.transaction() as conn:
            conn.execute("SELECT pg_sleep(3)")
        assert caught.value.error.code == "DEADLINE_EXCEEDED" and time.monotonic() - started < 2
        with db.transaction() as conn:  # the pooled connection carries nothing over
            assert conn.execute("SHOW statement_timeout").fetchone()[0] == "0"
    finally:
        db.close()


def test_a_slow_statement_inside_a_tool_call_ends_as_deadline_exceeded(world, monkeypatch):
    import time

    from indexer.tools import read as read_tool

    document_id = publish(world, "식별자 KX-1 언급.")
    runner = Runner(world)
    db = world.stores.db
    evaluate = read_tool._evaluate

    def slow(*args, **kwargs):
        if hasattr(db, "transaction") and type(db).__name__ == "Database":
            with db.transaction() as conn:
                conn.execute("SELECT pg_sleep(3)")
        else:
            time.sleep(1.2)  # memory: no statement to bound; the drop of late results still applies
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(read_tool, "_evaluate", slow)
    call = ToolCall.model_validate({
        "tool_call_id": "TS", "run_id": runner.run.run_id, "tool": "read", "snapshot_id": runner.run.snapshot_id,
        "request_context": runner.context.to_contract(), "deadline_ms": 500,
        "input": {"mode": "scan", "scan_scope": [{"document_id": document_id}], "scan_conditions": [KX]}})
    started = time.monotonic()
    result = world.agent.deps.executor.execute(call, runner.scope(), runner.token).result
    assert result.outcome == ToolOutcome.ERROR and result.error.code == "DEADLINE_EXCEEDED"
    assert time.monotonic() - started < 2.5


def test_qdrant_and_model_requests_get_at_most_the_remaining_time():
    import math

    import httpx
    from indexer.deadline import call_deadline, remaining
    from indexer.model_gateway.adapters.clients import CohereReranker, EmbeddingClient, EmbeddingProfile
    from indexer.search.vector_index import QdrantVectorIndex
    from qdrant_client import QdrantClient

    client = QdrantClient(":memory:")
    index = QdrantVectorIndex(client)
    index.ensure_space("space", 2)
    seen = []
    scroll = client.scroll

    def spy(*args, **kwargs):
        seen.append((kwargs.get("timeout"), remaining()))
        return scroll(*args, **kwargs)

    client.scroll = spy
    index.find_vectors("space", {"h"})
    with call_deadline(4.5):
        index.find_vectors("space", {"h"})
    assert seen[0] == (None, None)  # outside a call: as before
    timeout, left = seen[1]
    assert timeout is not None and timeout <= math.ceil(left) <= 5

    timeouts = []

    def handler(request):
        timeouts.append(request.extensions["timeout"]["read"])
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"model": "m", "data": [{"index": 0, "embedding": [1.0, 0.0]}]})
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.5}]})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    embedder = EmbeddingClient(http, "http://x", "", EmbeddingProfile("p", "m", "m", 2))
    reranker = CohereReranker(http, "http://x", "", "r")
    embedder.embed(["a"])
    with call_deadline(2.0):
        embedder.embed(["a"])
        reranker.rerank("q", ["a"], 1)
    assert timeouts[0] == 90 and 0 < timeouts[1] <= 2.0 and 0 < timeouts[2] <= 2.0
    assert remaining() is None  # nothing leaks after the call


# --- Round 4: a dataset table is checked by the cells a result depends on --------------------------------------


def test_a_ranked_hit_on_a_dataset_table_is_checked_by_the_table_items(world):
    document_id = _budget(world)
    runner = Runner(world)
    executed = runner.call("search", {"mode": "ranked", "query": "부서 품목 금액 수량 일자", "limit": 10})
    [item] = [item for item in executed.items if item.evidence.document_ids == [document_id]
              and item.evidence.element_ref.element_type == "table"]
    assert checked_by_table(world, document_id, item, _dataset_table(world, document_id))


def test_a_read_view_of_a_dataset_table_is_checked_by_the_table_items(world):
    document_id = _budget(world)
    table = _dataset_table(world, document_id)
    runner = Runner(world)
    data = {"mode": "view", "element_ref": element_ref(table).to_contract()}
    executed = runner.call("read", data)
    assert checked_by_table(world, document_id, executed.items[0], table)
    stored = world.agent.runs.get_tool_result(runner.run.run_id, executed.result.tool_call_id)
    again = world.agent.deps.executor.rehydrate("read", data, stored, runner.scope())
    assert [item.assess for item in again.items] == [item.assess for item in executed.items]


# --- Round 4: derived summaries state amounts; relations rest on both endpoints ---------------------------------


def test_a_query_summary_states_the_amount_its_value_means():  # R04-1
    from indexer.contract.query import TableQueryResult
    from indexer.tools.query import summary

    result = TableQueryResult.model_validate({
        "query_hash": "h", "sql": "select 1", "interpretation": "i", "tables": [],
        "columns": [{"name": "total", "sql_type": "DECIMAL(38,0)", "value_type": "integer", "unit": "원",
                     "unit_state": "confirmed"},
                    {"name": "n", "sql_type": "BIGINT", "value_type": "integer", "unit_state": "unconfirmed"}],
        "rows": [[{"raw": "100000", "value": "100000", "value_type": "integer"},
                  {"raw": "3", "value": "3", "value_type": "integer"}]],
        "row_count": 1, "truncated": False, "exhaustive": True, "lineage": {"level": "table"}, "warnings": [],
        "source_ranges": [], "checked_ranges": []})
    assert summary(result) == "1행: total = 100000 원, n = 3"


def test_a_calculation_expression_states_the_amounts_it_used(world):  # R04-1
    document_id = publish(world, "예산 1.5천원.")
    runner = Runner(world)
    _evidence(runner, "E1", document_id, TypedValue(raw="1.5", value=Decimal("1.5"), value_type="decimal", unit="원",
                                                    scale=Decimal(1000), unit_state="confirmed"))
    result = runner.call("calculate", {"operation": "sum", "operands": [{"source": {"evidence_id": "E1"}}],
                                       "target_unit": {"unit": "원", "scale": "1000"}}).result
    assert result.output["result"]["value"] == "1.5" and result.output["result"]["scale"] == "1000"
    assert result.output["expression"] == "sum(1500 원) = 1500 원"
    assert result.output["evidence"]["excerpt"] == "sum(1500 원) = 1500 원"


def _paragraphs(world, document_id):
    return world.stores.models.list_elements(document_id, 1, element_type="text").items[-2:]


def _relating(world, monkeypatch, document_id, source, target):
    """The stored structural layer holds one usable relation `source → target` (no test file builds one)."""
    from indexer.contract.model import Relation
    relation = Relation.model_validate({
        "relation_id": "rel-1", "document_id": document_id, "generation": 1, "relation_type": "describes",
        "layer": "structural", "source": {"element_ref": element_ref(source).to_contract()},
        "target": {"element_ref": element_ref(target).to_contract()},
        "provenance": {"origin": "source", "confidence": None},
        "evidence_locations": [location.to_contract() for location in target.source_locations],
        "usable_as_evidence": True})
    models = world.agent.deps.executor.models
    original = models.list_relations
    monkeypatch.setattr(models, "list_relations", lambda document, generation: [relation] if document == document_id
                        else original(document, generation))


def test_a_relation_rests_on_both_endpoints(world, monkeypatch):  # R16
    document_id = publish(world, "첫째 문단의 설명이다.", "교육혁신 둘째 문단이다.")
    source, target = _paragraphs(world, document_id)
    _relating(world, monkeypatch, document_id, source, target)
    runner = Runner(world)
    executed = runner.call("get_relations", {"from": {"element_ref": element_ref(source).to_contract()},
                                             "direction": "outgoing"})
    [item] = executed.items
    assert _covered(source.text, item) and _covered(target.text, item)  # both endpoints are checked
    assert item.evidence.document_ids == [document_id]
    assert [inner.element_ref.element_id for inner in item.evidence.inputs] == [source.element_id]


def _withholding(world, monkeypatch, marker):
    """The pre-provision check withholds exactly the items holding `marker` (a per-item outcome, as a shared
    assessment can give; the fake assessor would withhold the whole document)."""
    security = world.agent.deps.executor.security
    original = security.ensure_assessed

    def check(document_id, items, *args, **kwargs):
        found = original(document_id, items, *args, **kwargs)
        return replace(found, statuses=tuple("withheld" if marker in str(item.content) else status
                                             for item, status in zip(items, found.statuses, strict=True)))
    monkeypatch.setattr(security, "ensure_assessed", check)


def test_a_withheld_relation_leaves_no_trace_in_the_saved_output(world, monkeypatch):  # R15, R16
    document_id = publish(world, "첫째 문단의 설명이다.", "교육혁신 둘째 문단이다.")
    source, target = _paragraphs(world, document_id)
    _relating(world, monkeypatch, document_id, target, source)
    _withholding(world, monkeypatch, "교육혁신")  # the starting endpoint does not pass
    runner = Runner(world)
    executed = runner.call("get_relations", {"from": {"element_ref": element_ref(source).to_contract()},
                                             "direction": "incoming"})
    assert executed.items == [] and executed.result.outcome == ToolOutcome.PARTIAL
    assert "rel-1" not in json.dumps(world.agent.runs.get_tool_result(runner.run.run_id, "T1"))


def test_a_read_view_keeps_no_content_that_did_not_pass(world, monkeypatch):  # R15
    document_id = publish(world, "첫째 문단의 설명이다.", "교육혁신 둘째 문단이다.")
    first, second = _paragraphs(world, document_id)
    _withholding(world, monkeypatch, "교육혁신")
    runner = Runner(world)
    kept = runner.call("read", {"mode": "view", "element_ref": element_ref(first).to_contract(),
                                "context": {"before": 1, "after": 1}}).result
    assert kept.outcome == ToolOutcome.PARTIAL and kept.output["element"]["element_id"] == first.element_id
    assert "교육혁신" not in json.dumps(world.agent.runs.get_tool_result(runner.run.run_id, "T1"), ensure_ascii=False)
    gone = runner.call("read", {"mode": "view", "element_ref": element_ref(second).to_contract(),
                                "context": {"before": 1, "after": 1}}).result
    assert gone.outcome != ToolOutcome.OK
    assert "교육혁신" not in json.dumps(world.agent.runs.get_tool_result(runner.run.run_id, "T2"), ensure_ascii=False)



def test_a_calculation_over_an_unconfirmed_query_result_is_unconfirmed(world):  # R23
    from indexer.contract.agent import EvidenceItem
    table = _dataset_table(world, _budget(world))
    runner = Runner(world)
    total = runner.call("query", _sql(table, 'select sum("금액(원)") as total from t1'))
    [item] = total.items
    runner.evidence["E1"] = EvidenceItem(evidence_id="E1", evidence_ref=item.evidence, assessments=[])
    stored = world.agent.runs.get_tool_result(runner.run.run_id, total.result.tool_call_id)
    warned = {**stored, "output": {**stored["output"], "warnings": ["truncated"]}}
    result = runner.call("calculate", {"operation": "round", "rounding": {"mode": "half_up", "digits": 0},
                                       "operands": [{"source": {"evidence_id": "E1"}}]},
                         tool_result=lambda call_id: warned if call_id == total.result.tool_call_id else None).result
    assert result.outcome == ToolOutcome.OK and result.output["warnings"] == ["truncated"]
    by_cell = runner.call("calculate", {"operation": "round", "rounding": {"mode": "half_up", "digits": 0},
                                        "operands": [{"source": {"query_result": {
                                            "run_id": runner.run.run_id, "tool_call_id": total.result.tool_call_id},
                                            "row": 0, "column": "total"}}]},
                         evidence_of_call=lambda call_id: runner.evidence["E1"]).result
    assert by_cell.outcome == ToolOutcome.OK, by_cell.error
    assert by_cell.output["result"]["unit"] == "원"


def test_a_percent_result_stays_a_percent(world):  # R21-2
    document_id = publish(world, "달성률 50%.")
    runner = Runner(world, question="50%와 2 의 곱과 몫은?")
    _evidence(runner, "E1", document_id, TypedValue(raw="50%", value=Decimal("0.5"), value_type="percent", unit="%",
                                                    unit_state="confirmed"))
    base, two = {"source": {"evidence_id": "E1"}}, {"source": {"question_literal": "2"}}
    for operation, shown in (("multiply", "100 %"), ("divide", "25 %")):
        result = runner.call("calculate", {"operation": operation, "operands": [base, two]}).result
        assert result.outcome == ToolOutcome.OK, (operation, result.error)
        value = TypedValue.model_validate(result.output["result"])
        assert value.value_type == "percent" and value.amount_text() == shown, operation
    given = runner.call("calculate", {"operation": "sum", "operands": [  # 50 with the unit % is the ratio 0.5
        {"source": {"evidence_id": "E1"}, "value": {"raw": "50", "value": "50", "value_type": "decimal",
                                                    "unit": "%", "unit_state": "confirmed"}}]}).result
    assert given.outcome == ToolOutcome.OK
    scaled = runner.call("calculate", {"operation": "convert_unit", "operands": [base],
                                       "target_unit": {"unit": "%", "scale": "1000"}}).result
    assert scaled.outcome == ToolOutcome.ERROR and scaled.error.code == "UNIT_MISMATCH"


def test_a_long_hit_excerpt_shows_where_the_search_matched():
    from indexer.tools.search import focused_excerpt

    header = "No. | Feature | 설정 방법"
    rows = [f"{index} | 기능{index} | 설정 {'x' * 40}" for index in range(1, 80)]
    rows[40] = "41 | Health-aware Routing | enable_health_routing: true"
    text = "\n".join([header, *rows])
    representation = "No.: 41 | Feature: Health-aware Routing | 설정 방법: enable_health_routing: true"
    ranked = focused_excerpt(text, representation=representation, limit=300)
    assert ranked.startswith(header) and "Health-aware Routing" in ranked and "기능1 " not in ranked
    exact = focused_excerpt(text, values=["health-aware routing"], limit=300)
    assert "enable_health_routing" in exact
    assert focused_excerpt(text, representation="nothing here", limit=300) == text[:300]  # unlocated: the start
    assert focused_excerpt("short text", representation=representation) == "short text"


def test_query_aliases_name_distinct_views():
    import pytest
    from indexer.contract.query import TableQuery
    from indexer.tools.common import ToolFailure
    from indexer.tools.query import parse_query

    ref = {"document_id": "d", "generation": 1, "element_id": "e", "element_type": "table"}
    for aliases in (["t", "t"], ["t", "t__all"], ["a", "a__cells"]):
        data = {"tables": [{"alias": alias, "target": ref} for alias in aliases], "sql": "select 1",
                "interpretation": "x"}
        with pytest.raises(ToolFailure) as refused:
            parse_query(data)
        assert refused.value.error.code == "TOOL_INPUT_INVALID"
    assert TableQuery.model_validate({"tables": [{"alias": "t1", "target": ref}, {"alias": "t2", "target": ref}],
                                      "sql": "select 1", "interpretation": "x"})
