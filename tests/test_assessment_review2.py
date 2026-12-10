"""#61 second review (R02-1, R06-1, R06-2, R07-1, R09-1): logical assessment targets apart from source elements,
assessment states and errors kept from the search to the executor, table context in every block, and the cost of
the assessment history."""
from tests.support.contract_suite import implementations
from tests.support.store_data import USER, assessment
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import para
from tests.test_security_service import FakeGateway, register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- R07-1 -------------------------------------------------------------------------------------------------------

def test_r07_1_valid_assessments_read_each_record_once(monkeypatch):
    from indexer.security import rules

    calls = []
    original = rules.item_keys
    monkeypatch.setattr(rules, "item_keys", lambda record: calls.append(record) or original(record))
    history = [assessment(f"a{index}", unit=f"u{index % 50}") for index in range(400)]
    valid = rules.valid_assessments(history)
    assert len(calls) == len(history)  # one pass, not every later record per record
    assert [record.assessment_id for record in valid] == [f"a{index}" for index in range(350, 400)]


def test_r07_1_a_record_reads_the_history_once(stores):
    """Recording reads the document's history once: `previous_assessment_id` comes from the same read."""
    from tests.test_assessment_review import CountingStore

    register(stores)
    service(stores, FakeGateway()).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)
    counting = CountingStore(stores.security)
    from indexer.security.service import SecurityService

    svc = SecurityService(counting, stores.documents, service(stores)._base, FakeGateway(), clock=stores.clock.now,
                          wait=lambda seconds: None)
    svc.assess("d1", [para("u1", 1, "바뀐 본문")], trigger="reprocess", requested_by=USER)
    assert counting.counts["list_assessments"] == 1
    [first, second] = stores.security.list_assessments("d1")
    assert second.previous_assessment_id == first.assessment_id


def test_r07_1_an_idempotent_retry_of_a_record_is_accepted(stores):
    """A record given again (a retried write) keeps the `previous_assessment_id` found when it was recorded."""
    from indexer.store.security.interface import item_key

    register(stores)
    first, second = (assessment(name, unit="u1").model_copy(update={"trigger": "query", "run_id": "r1"})
                     for name in ("a1", "a2"))
    svc = service(stores, FakeGateway())
    svc.record(first, initial_item_keys=[item_key(item) for item in first.target.items])
    svc.record(second)
    state = svc.record(second)
    assert [record.previous_assessment_id for record in stores.security.list_assessments("d1")] == [None, "a1"]
    assert state.latest_assessment_id == "a2"


# --- R06-1, R06-2 ------------------------------------------------------------------------------------------------

def _agent_world(backend):
    from tests.support.agent import agent_world
    from tests.support.ingestion import content_world

    # #61 tests the element-level (`content`) assessment mode (3.13 #51)
    return content_world(lambda request: agent_world(request, backend))


agent = implementations(memory=_agent_world("memory"), postgres=_agent_world("postgres"))


def _answering(monkeypatch, reply):
    from tests.support.ingestion import KeywordAssessor

    monkeypatch.setattr(KeywordAssessor, "__call__", lambda self, request: reply)


def test_r06_1_a_search_whose_checks_did_not_complete_is_partial_not_empty(agent, monkeypatch):
    """Every candidate's check before reranking failed: the search is `partial` with the documents unprocessed and
    the check's error, never an empty result (a verified absence)."""
    from indexer.contract.errors import make_error
    from indexer.security import AssessorReply

    from tests.support.security import forget_assessments
    from tests.test_tools import Runner, publish

    document_id = publish(agent, "교육혁신 사업 예산은 1,200원이다.")
    forget_assessments(agent, document_id)
    _answering(monkeypatch, AssessorReply(status="failed", error=make_error("DEPENDENCY_UNAVAILABLE", "down")))
    result = Runner(agent).call("search", {"mode": "ranked", "query": "교육혁신 사업 예산", "limit": 5,
                                           "rerank": True}).result
    assert result.outcome == "partial" and result.error.code == "SECURITY_CHECK_INCOMPLETE"
    assert result.error.retryable  # the provider failure is retryable
    assert [item.document_id for item in result.performed.unprocessed_ranges] == [document_id]
    assert document_id not in {item.document_id for item in result.performed.completed_ranges}
    assert result.output["hits"]["items"] == []  # nothing unchecked reaches the reranker or the result


def test_r06_1_a_refused_candidate_leaves_the_search_complete(agent, monkeypatch):
    """A policy refusal is not an unfinished check: the search stays a normal result, without the refused content
    (other candidates judged on their own are still given, #61 review N02)."""
    from tests.support.security import forget_assessments
    from tests.test_tools import Runner, publish

    document_id = publish(agent, "교육혁신 사업 예산은 1,200원이다.")
    forget_assessments(agent, document_id)
    agent.assessor.marker = "1,200원"
    result = Runner(agent).call("search", {"mode": "ranked", "query": "교육혁신 사업 예산", "limit": 5,
                                           "rerank": True}).result
    assert result.error is None and not result.performed.unprocessed_ranges
    assert "1,200원" not in str(result.output)


def test_r06_2_a_check_keeps_the_retryability_of_its_error(stores):
    from indexer.contract.errors import ErrorCategory, make_error
    from indexer.security import AssessorReply

    from tests.test_security_service import context

    register(stores)
    service(stores, FakeGateway()).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)

    def check(reply):
        found = service(stores, FakeGateway(reply)).ensure_assessed(
            "d1", [para("u2", 1, "새 본문")], "query", context(USER), generation=1, run_id="r1")
        return found.statuses[0], found.retryable_at(0)

    assert check(AssessorReply(status="failed", error=make_error("DEPENDENCY_UNAVAILABLE", "down"))) == (
        "failed", True)
    assert check(AssessorReply(status="no_model", error=make_error(
        "MODEL_UNAVAILABLE", "none", category=ErrorCategory.UNSUPPORTED))) == ("failed", False)
    assert check(AssessorReply(status="output", output={"classification": "nonsense"})) == ("failed", False)
    assert check(AssessorReply(status="failed", error=make_error("DEADLINE_EXCEEDED", "late"))) == ("timeout", True)


# --- R02-1 -------------------------------------------------------------------------------------------------------

def test_r02_1_texts_generated_from_one_element_are_separate_targets_and_depend_on_it(agent):
    """The overview and the first section's summary, anchored at the same element, are two targets of their own;
    an overview entry is checked with the elements it was made from."""
    from indexer.security.elements import element_check_items, generated_text_item
    from indexer.store.security.interface import identity_key
    from indexer.tools.read import _overview_entry

    from tests.test_tools import Runner, publish

    document_id = publish(agent, "가 문단", "나 문단")
    elements = agent.stores.models.list_elements(document_id, 1).items
    anchor = elements[-1]
    every = [element.element_id for element in elements]
    overview = generated_text_item(anchor, "문서 개요", "document_overview", None, every)
    summary = generated_text_item(anchor, "첫 절 요약", "section_summary", elements[0].element_id, every)
    assert identity_key(overview) != identity_key(summary)
    assert identity_key(overview) not in {identity_key(item) for item in element_check_items(anchor)}
    entry = {"kind": "section_summary", "representation_id": "rep1", "anchor": anchor.element_id,
             "section": elements[0].element_id, "text": "첫 절 요약", "sources": [],
             "made_from": [element.element_id for element in elements]}
    item = _overview_entry(agent.stores.models, Runner(agent).scope(), document_id, 1, entry)
    assert item.assess[0] == summary
    assert item.assess[1:] == [found for element in elements for found in element_check_items(element)]


def test_r02_1_a_table_has_one_reading_as_targets(agent):
    """The upload assessment reads a table as the grid its dataset is built from, never also as its element's
    cells: no target is recorded with two contents, and extraction assesses nothing again."""
    from collections import defaultdict

    from indexer.store.security.interface import identity_key

    from tests.support.dataset_files import budget_xlsx

    document_id = agent.upload(budget_xlsx(), name="budget.xlsx").document_id
    worker = agent.ingestion.worker(owner="w")
    worker.run_once()  # inspect
    worker.run_once()  # assess
    upload_calls = len(agent.assessor.calls)
    agent.run()
    assert agent.phase(document_id) == "basic_published" and len(agent.assessor.calls) == upload_calls
    contents = defaultdict(set)
    for record in agent.stores.security.list_assessments(document_id):
        for item in record.target.items:
            contents[identity_key(item)].add(item.content_hash)
    assert contents and all(len(hashes) == 1 for hashes in contents.values())


def test_r02_1_a_dataset_table_with_no_check_items_is_not_provided(agent):
    from indexer.security.elements import element_check_items

    from tests.support.dataset_files import budget_xlsx
    from tests.test_security_service import context

    document_id = agent.upload(budget_xlsx(), name="budget.xlsx").document_id
    agent.run()
    table = next(item for item in agent.stores.models.list_elements(document_id, 1, element_type="table").items
                 if item.extension and item.extension.data.get("representation") == "dataset")
    from indexer.contract.model import TableExtension

    older = [{key: value for key, value in item.items() if key != "subject"}
             for item in table.extension.data["check_items"]]  # recorded before the subjects
    for check_items in ([], older):
        stored = table.model_copy(update={"extension": table.extension.model_copy(
            update={"data": {**table.extension.data, "check_items": check_items}})})
        TableExtension.model_validate(stored.extension.data)  # it still reads
        items = element_check_items(stored)
        assert items and all(item.content is None for item in items)
        check = agent.ingestion.security.ensure_assessed(document_id, items, "query", context(USER), generation=1,
                                                         run_id="r1")
        assert set(check.statuses) == {"withheld"}


# --- R09-1 -------------------------------------------------------------------------------------------------------

def _rows(count, header="계좌번호"):
    from indexer.security.elements import TABLE_BLOCK_ROWS, TableCell

    return [TableCell(0, 0, 1, 1, header, None, True)] + [
        TableCell(row, 0, 1, 1, "1234567890", None, False) for row in range(1, TABLE_BLOCK_ROWS * 2 + count)]


def test_r09_1_every_block_is_read_with_the_header_cells_of_its_table():
    from indexer.contract.values import SourceLocation
    from indexer.security.elements import table_block_items

    location = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="sheet")
    first, second, third = table_block_items(location, "e1", _rows(3))
    assert "context" not in first.content  # its header is among its own cells
    assert second.content["context"]["band"] == third.content["context"]["band"] == [
        [0, 0, 1, 1, "계좌번호", None, True]]
    renamed = table_block_items(location, "e1", _rows(3, header="수량"))
    assert renamed[1].subject == second.subject and renamed[1].content_hash != second.content_hash  # judged again


def test_r09_1_every_row_unit_sent_to_the_model_keeps_its_context():
    import json
    from types import SimpleNamespace

    from indexer.contract.ingestion import SecurityAssessmentCriteria
    from indexer.contract.values import SourceLocation
    from indexer.security import AssessmentRequest, BaseInstructions
    from indexer.security.elements import judgment_units, table_block_items
    from indexer.security.gateway_assessor import GatewayAssessor

    sent = []

    class Gateway:
        def decide(self, call):
            return SimpleNamespace(model=SimpleNamespace(settings={"context_tokens": 1700, "max_output_tokens": 500}))

        def run(self, decision, call, operation):
            return operation(self)

        def complete(self, payload, timeout):
            # a model taking one row at most (#61 review N09-1: only a refusal splits a target)
            import httpx

            items = json.loads(payload["messages"][1]["content"])["items"]
            if sum(len(item["content"].encode()) for item in items) > limit:
                request = httpx.Request("POST", "http://model/chat/completions")
                raise httpx.HTTPStatusError("too long", request=request, response=httpx.Response(
                    400, request=request, text="maximum context length exceeded"))
            sent.extend(items)
            return SimpleNamespace(value={"choices": [{"message": {"content": json.dumps(
                {"classification": "general", "confidence": 0.9, "findings": [],
                 "items": [{"index": index, "classification": "general"} for index in range(len(items))]})}}]},
                usage=None)

    location = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="sheet")
    second = table_block_items(location, "e1", _rows(3))[1]
    limit = max(len(unit.encode()) for unit in judgment_units(second.content))
    request = AssessmentRequest(document_id="d1", trigger="upload", items=(second,),
                                document_policy={"external_transfer": "allowed", "policy_version": "p1"},
                                request_policy=None, base_instructions=BaseInstructions("b", "base"),
                                additional_instructions=None,
                                criteria=SecurityAssessmentCriteria(base_version="b",
                                                                    additional_instructions_version=None))
    reply = GatewayAssessor(Gateway())(request)
    assert len(sent) > 1
    # the block refused whole: sent in parts of whole rows, each row with its context, nothing lost
    rows = [row for item in sent for row in item["content"].split("\n[column header] 0,0: 계좌번호\n")]
    assert all(item["content"].startswith("[column header] 0,0: 계좌번호\n") for item in sent)
    cells = [line for row in rows for line in row.splitlines() if not line.startswith("[column header]")]
    assert cells == [f"{cell[0]},{cell[1]}: {cell[4]}" for cell in second.content["cells"]]  # nothing lost
    # #61 review N05-1 (the user's decision of 2026-12-10): the combination across the parts of one target was not
    # judged, and no part is sensitive — the block fails instead of being settled from its parts
    assert reply.status == "failed" and reply.error.code == "SECURITY_COMBINATION_UNCONFIRMED"


def test_r09_1_a_long_table_is_assessed_once_with_its_context(agent):
    """A table of more than one block: the upload reads the cells its dataset will store, header marks included,
    so the extraction finds every block assessed; the later blocks carry the header."""
    from indexer.security.elements import TABLE_BLOCK_ROWS

    from tests.support.ingestion import docx_bytes

    rows = [["사번", "부서"]] + [[f"{index:06d}", "총무"] for index in range(TABLE_BLOCK_ROWS + 10)]
    document_id = agent.upload(docx_bytes("인사 표", table=rows)).document_id
    worker = agent.ingestion.worker(owner="w")
    worker.run_once()  # inspect
    worker.run_once()  # assess
    upload_calls = len(agent.assessor.calls)
    agent.run()
    assert agent.phase(document_id) == "basic_published" and len(agent.assessor.calls) == upload_calls
    contents = [item.content for request in agent.assessor.calls for item in request.items
                if item.content and "cells" in item.content]
    assert any(any(cell[4] == "사번" for cell in (content.get("context") or {}).get("band", []))
               for content in contents)

