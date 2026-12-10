"""#61 review R01–R10: the security assessment of published content — item identity, the first assessment's
completion, what a dataset table's items are made of, query-time results and the approval, deadlines, policy
withholding, the read path's cost, coverage causes, streaming and data published before the change."""
import threading
import time

import pytest
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import SourceLocation, SourceRange
from indexer.security import AssessorReply, assessment_value, make_item

from tests.support.contract_suite import implementations
from tests.support.store_data import ADMIN, USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_security_service import FakeGateway, context, register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


def para(unit: str, number: int, text: str, document_id: str = "d1"):
    """A body text item of paragraph `number` of `unit`."""
    location = SourceLocation(document_id=document_id, source_unit_id=unit, unit_kind="page", page_number=1,
                              paragraph_path=[number])
    source_range = SourceRange(document_id=document_id, source_unit_ids=[unit], source_locations=[location])
    return make_item(source_range, "body_text", assessment_value("body_text", text=text))


class MarkerGateway(FakeGateway):
    """Each item `sensitive` (with a finding) when it holds `marker`, `general` otherwise."""

    def __init__(self, marker="기밀"):
        super().__init__()
        self.marker = marker

    def __call__(self, request):
        from tests.support.ingestion import marked_output

        self.calls.append(request)
        return AssessorReply(status="output", output=marked_output(
            request, lambda item: self.marker in str(item.content)))


# --- R01 ---------------------------------------------------------------------------------------------------------

def test_r01_first_assessment_settles_whatever_batches_the_items_fell_into(stores):
    """The same item twice among the first assessment's items: completion is decided per item, so the batches
    the model calls were cut into do not keep the document `not_evaluated`."""
    from indexer.security.service import ASSESS_BATCH_CHARS

    register(stores)
    big = para("u1", 1, "가" * (ASSESS_BATCH_CHARS * 7 // 12))
    second = para("u1", 2, "나" * (ASSESS_BATCH_CHARS // 4))
    third = para("u1", 3, "다" * (ASSESS_BATCH_CHARS // 4))
    gateway = FakeGateway()
    outcome = service(stores, gateway).assess("d1", [big, second, third, big], trigger="upload", requested_by=USER)
    assert set(outcome.statuses) == {"assessed"}
    assert stores.security.get_state("d1").approval_state == "not_required"
    assert sum(len(request.items) for request in gateway.calls) == 3  # every distinct item sent once


# --- R02 ---------------------------------------------------------------------------------------------------------

def test_r02_row_parts_of_one_table_are_separate_targets(stores):
    """A table's row blocks assessed in separate records: a later general block never replaces an earlier sensitive
    one, which stays the ground of the approval it needs."""
    from indexer.security.elements import TABLE_BLOCK_ROWS, TableCell, table_block_items

    register(stores)
    location = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind=SourceUnitKind.SHEET,
                              sheet_name="S", a1_range="A1:B200")
    cells = [TableCell(0, 0, 1, 1, "항목", None, True), TableCell(0, 1, 1, 1, "값", None, True),
             TableCell(1, 0, 1, 1, "기밀" + "가" * 7000, None, False),
             TableCell(TABLE_BLOCK_ROWS + 1, 0, 1, 1, "나" * 7000, None, False)]
    parts = table_block_items(location, "e1", cells)
    assert len(parts) == 2 and parts[0].subject != parts[1].subject
    service(stores, MarkerGateway()).assess("d1", parts, trigger="upload", requested_by=USER)
    state = stores.security.get_state("d1")
    sensitive = [record.assessment_id for record in stores.security.list_assessments("d1")
                 if record.classification == "sensitive"]
    assert state.approval_state == "pending" and sensitive and state.approval_basis_assessment_ids == sensitive


def test_r02_elements_sharing_a_location_are_separate_targets(agent):
    """DOCX paragraphs carry only the whole-file location: each paragraph is still its own target (its element),
    so a record of one paragraph never replaces another's, and the upload's items are the published ones."""
    from collections import Counter

    from indexer.security.elements import element_check_items
    from indexer.store.security.interface import identity_key

    from tests.test_tools import publish

    calls_before = len(agent.assessor.calls)
    document_id = publish(agent, "가 문단", "나 문단", "다 문단")
    elements = agent.stores.models.list_elements(document_id, 1).items
    items = [item for element in elements for item in element_check_items(element)]
    assert len({location.model_dump_json() for element in elements for location in element.source_locations}) == 1
    assert max(Counter(identity_key(item) for item in items).values()) == 1
    assert all(agent.ingestion.security.assessed(document_id, items))
    assert len(agent.assessor.calls) == calls_before + 1  # assessed once, at upload


# --- R04 ---------------------------------------------------------------------------------------------------------

def test_r04_query_time_result_other_than_general_is_neither_recorded_nor_provided(stores):
    """An approver's document is searchable with sensitive content; a query-time result that is not `general`
    is still not recorded and not provided (only general data is recorded and provided at query time)."""
    register(stores, owner=ADMIN)
    svc = service(stores, MarkerGateway())
    svc.assess("d1", [para("u1", 1, "기밀 본문")], trigger="upload", requested_by=ADMIN)
    before = stores.security.get_state("d1")
    assert before.approval_state == "not_required" and before.classification == "sensitive"
    check = svc.ensure_assessed("d1", [para("u2", 1, "기밀 새 내용")], "query", context(USER), generation=1,
                                run_id="r1")
    assert check.statuses == ("withheld",)
    assert len(stores.security.list_assessments("d1")) == 1


def test_r04_query_time_general_result_keeps_the_approval_even_with_findings(stores):
    register(stores)
    svc = service(stores, MarkerGateway())
    svc.assess("d1", [para("u1", 1, "기밀 본문")], trigger="upload", requested_by=USER)
    state = stores.security.get_state("d1")
    svc.decide(context(ADMIN), "d1", state.approval_basis_assessment_ids, state.state_version, "approved", "ok")
    approved = stores.security.get_state("d1")
    finding = AssessorReply(status="output", output={"classification": "general", "confidence": 0.5, "findings": [
        {"category": "c", "reason": "r", "item_indexes": [0]}]})
    check = service(stores, FakeGateway(finding)).ensure_assessed(
        "d1", [para("u2", 1, "새 본문")], "query", context(USER), generation=1, run_id="r1")
    after = stores.security.get_state("d1")
    assert check.statuses == ("provisionable",)
    assert (after.approval_state, after.approval_basis_assessment_ids, after.classification) == (
        approved.approval_state, approved.approval_basis_assessment_ids, approved.classification)


def test_r06_a_refusal_and_the_ways_of_not_completing_are_told_apart(stores):
    """A query-time check tells a policy refusal (`withheld`, reused for the run) from a call that did not
    complete: `failed` (a provider error), `timeout` (the deadline) and `incomplete` (a request-only
    restriction). None of them is recorded."""
    from indexer.contract.errors import make_error

    register(stores)
    service(stores, FakeGateway()).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)

    def check(reply, run_id="r1", text="새 본문"):
        return service(stores, FakeGateway(reply)).ensure_assessed(
            "d1", [para("u2", 1, text)], "query", context(USER), generation=1, run_id=run_id).statuses

    failed = AssessorReply(status="failed", error=make_error("DEPENDENCY_UNAVAILABLE", "down"))
    late = AssessorReply(status="failed", error=make_error("DEADLINE_EXCEEDED", "late"))
    only_request = AssessorReply(status="no_model", request_only=True)
    assert check(failed) == ("failed",) and check(late) == ("timeout",)
    restricted = service(stores, FakeGateway(only_request)).ensure_assessed(
        "d1", [para("u2", 1, "새 본문")], "query", context(USER, {"external_transfer": "denied",
                                                                  "policy_version": "p2"}),
        generation=1, run_id="r1").statuses
    assert restricted == ("incomplete",)
    svc = service(stores, MarkerGateway())
    first = svc.ensure_assessed("d1", [para("u3", 1, "기밀 내용")], "query", context(USER), generation=1, run_id="r9")
    again = svc.ensure_assessed("d1", [para("u3", 1, "기밀 내용")], "query", context(USER), generation=1, run_id="r9")
    assert first.statuses == again.statuses == ("withheld",) and len(svc._assessor.calls) == 1
    other = svc.ensure_assessed("d1", [para("u3", 1, "기밀 내용")], "query", context(USER), generation=1, run_id="r10")
    assert other.statuses == ("withheld",) and len(svc._assessor.calls) == 2  # another run judges for itself
    assert len(stores.security.list_assessments("d1")) == 1


# --- R05 ---------------------------------------------------------------------------------------------------------

def test_r05_waiting_for_a_provider_slot_ends_at_the_deadline():
    from indexer.deadline import DeadlineExceeded, call_deadline
    from indexer.model_gateway.limits import ProviderLimiter

    limiter = ProviderLimiter(max_concurrency=1)
    held, release = threading.Event(), threading.Event()

    def hold():
        limiter.run("p", lambda: (held.set(), release.wait(5)))

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(5)
    started = time.monotonic()
    try:
        with call_deadline(0.2), pytest.raises(DeadlineExceeded):
            limiter.run("p", lambda: "called")
        assert time.monotonic() - started < 1.5
    finally:
        release.set()
        thread.join()


def test_r05_model_work_outside_a_tool_call_follows_the_run_deadline():
    """A query-time assessment reached outside a tool call (a table card, the check right before the answer)
    starts no model call once the run's deadline passed, and its request never outlives it."""
    from indexer.deadline import DeadlineExceeded, model_timeout, run_deadline

    with run_deadline(5):
        assert 0 < model_timeout(120) <= 5
    with run_deadline(0), pytest.raises(DeadlineExceeded):
        model_timeout(120)
    assert model_timeout(120) == 120  # outside a run nothing changes


def test_r05_a_query_time_assessment_past_the_run_deadline_is_a_timeout(stores):
    from indexer.deadline import run_deadline

    register(stores)
    service(stores, FakeGateway()).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)
    gateway = FakeGateway()
    with run_deadline(0):
        check = service(stores, gateway).ensure_assessed("d1", [para("u2", 1, "새 본문")], "query", context(USER),
                                                        generation=1, run_id="r1")
    assert check.statuses == ("timeout",) and not gateway.calls


# --- R07 ---------------------------------------------------------------------------------------------------------

class CountingStore:
    def __init__(self, inner):
        self.inner, self.counts = inner, {}

    def __getattr__(self, name):
        found = getattr(self.inner, name)
        if not callable(found):
            return found

        def counted(*args, **kwargs):
            self.counts[name] = self.counts.get(name, 0) + 1
            return found(*args, **kwargs)
        return counted


def test_r07_a_provision_check_of_assessed_items_is_one_read(stores):
    from indexer.security.service import SecurityService

    register(stores)
    items = [para(unit, number, f"{unit} 본문 {number}") for unit in ("u1", "u2", "u3") for number in (1, 2)]
    base = service(stores, FakeGateway())
    base.assess("d1", items, trigger="upload", requested_by=USER)
    counting, gateway = CountingStore(stores.security), FakeGateway()
    svc = SecurityService(counting, stores.documents, base._base, gateway, clock=stores.clock.now,
                          wait=lambda seconds: None)
    check = svc.ensure_assessed("d1", items, "query", context(USER), generation=1, run_id="r1")
    assert set(check.statuses) == {"provisionable"} and not gateway.calls
    assert counting.counts.get("item_states") == 1
    assert "list_assessments" not in counting.counts


# --- R03, R09 ----------------------------------------------------------------------------------------------------

def test_r03_r09_a_streamed_sheet_is_assessed_from_the_cells_its_dataset_writes(tmp_path):
    """The items of a streamed sheet come from the cells layer the builder writes in its one writing pass — the
    shown text and the stored value a query serves — and go out block by block: the source is read twice (profile,
    write), never a third time, and no block is held after it is emitted."""
    from contextlib import contextmanager

    import duckdb
    from indexer.datasets.build import DatasetBuilder, StreamSource
    from indexer.security.elements import TABLE_BLOCK_ROWS, TableItems
    from indexer.store.base import MemoryDatabase
    from indexer.store.datasets.memory import MemoryTableDatasetStore
    from indexer.store.objects.filesystem import FileSystemObjectStore

    from tests.test_dataset_build import Models

    rows_count, opened = TABLE_BLOCK_ROWS * 2 + 5, []

    @contextmanager
    def rows():
        opened.append(1)
        yield iter([(2 + index, False, {1: {"display_text": "123457", "value": 123456.789123, "value_type": "number",
                                            "address": f"A{2 + index}"}})
                    for index in range(rows_count)])

    source = StreamSource(sheet="S", header_row=1, left=1, right=1, headers={1: {"display_text": "금액",
                                                                                 "address": "A1"}},
                          row_count=rows_count, rows=rows)
    location = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="sheet", sheet_name="S",
                              a1_range=f"A1:A{rows_count + 1}")
    emitted = []
    items = TableItems(location, "e1", emitted.append)
    builder = DatasetBuilder(FileSystemObjectStore(tmp_path / "objects"),
                             MemoryTableDatasetStore(MemoryDatabase(), Models()))
    built = builder.build("d1", 1, "e1", location, source, 1, cells=items.add)
    recorded = items.close(caption=built.dataset.caption)
    assert built.dataset.status == "ready" and len(opened) == 2
    assert len(emitted) == len(recorded) == 3 and all(item.content is None for item in recorded)
    first = {(cell[0], cell[1]): cell for cell in emitted[0].content["cells"]}
    assert first[(0, 0)][4:] == ["금액", None, True]  # the header the structure marks
    assert first[(1, 0)][4:] == ["123457", "123456.789123", False]  # shown and stored value
    [cells] = [file for file in built.dataset.files if file.layer == "cells"]
    raw = duckdb.read_parquet(str(builder.objects.local_path(cells.object_key)))
    assert raw.query("c", "select distinct raw from c where not header").fetchall() == [("123456.789123",)]


def test_r09_a_request_larger_than_the_model_input_is_packed_into_calls_of_whole_units():
    """With the model's context known, a request larger than one call goes in several calls, each carrying whole
    judgment units — nothing is cut off, every unit reaches the model once — and each item keeps its own result.
    A unit larger than one call is never cut (#61 review N05): its assessment fails without a call."""
    from types import SimpleNamespace

    from indexer.contract.ingestion import SecurityAssessmentCriteria
    from indexer.security import AssessmentRequest, BaseInstructions
    from indexer.security.gateway_assessor import GatewayAssessor

    sent = []

    class Gateway:
        def decide(self, call):
            return SimpleNamespace(model=SimpleNamespace(settings={"context_tokens": 6000,
                                                                   "max_output_tokens": 1000}))

        def run(self, decision, call, operation):
            return operation(self)

        def complete(self, payload, timeout):
            import json

            items = json.loads(payload["messages"][1]["content"])["items"]
            sent.append(items)
            marked = ["기밀" in item["content"] for item in items]
            output = {"classification": "sensitive" if any(marked) else "general", "confidence": 0.9,
                      "items": [{"index": index, "classification": "sensitive" if flag else "general"}
                                for index, flag in enumerate(marked)],
                      "findings": [{"category": "c", "reason": "r", "item_indexes": [index]}
                                   for index, flag in enumerate(marked) if flag]}
            return SimpleNamespace(value={"choices": [{"message": {"content": json.dumps(output)}}]}, usage=None)

    def request_of(items):
        return AssessmentRequest(document_id="d1", trigger="upload", items=tuple(items),
                                 document_policy={"external_transfer": "allowed", "policy_version": "p1"},
                                 request_policy=None, base_instructions=BaseInstructions("b", "base"),
                                 additional_instructions=None,
                                 criteria=SecurityAssessmentCriteria(base_version="b",
                                                                     additional_instructions_version=None))

    texts = [" ".join(f"문단{index}-{word}" for word in range(40)) for index in range(40)]
    texts[30] += " 기밀"
    reply = GatewayAssessor(Gateway())(request_of([para("u1", index + 1, text) for index, text in enumerate(texts)]))
    assert len(sent) > 1 and all(len(" ".join(i["content"] for i in items).encode()) < 6000 for items in sent)
    assert [item["content"] for items in sent for item in items] == texts  # each whole, once, in order
    assert reply.status == "output" and reply.output["classification"] == "sensitive"
    assert [item["classification"] for item in reply.output["items"]] == ["general"] * 30 + ["sensitive"] + \
        ["general"] * 9
    assert [finding["item_indexes"] for finding in reply.output["findings"]] == [[30]]

    sent.clear()
    big = para("u1", 99, " ".join(f"단어{index}" for index in range(2000)))
    reply = GatewayAssessor(Gateway())(request_of([para("u1", 1, "짧은 본문"), big]))
    # #61 review N09, N10: the planned call size never fails a target — a unit larger than it goes in a call of its
    # own (only the provider's refusal of it alone fails it), and it never keeps another target from being judged
    assert [[item["content"] for item in items] for items in sent] == [["짧은 본문"], [big.content["text"]]]
    assert reply.status == "output" and not reply.failures


# --- worlds (ingestion, tools) ------------------------------------------------------------------------------------

def _agent_world(backend):
    from tests.support.agent import agent_world
    from tests.support.ingestion import content_world

    # #61 tests the element-level (`content`) assessment mode (3.13 #51)
    return content_world(lambda request: agent_world(request, backend))


agent = implementations(memory=_agent_world("memory"), postgres=_agent_world("postgres"))


def _marked(world, before: int, marker: str) -> list:
    return [request for request in world.assessor.calls[before:]
            if marker in str([item.content for item in request.items])]


# --- R06 ---------------------------------------------------------------------------------------------------------

def test_r06_a_policy_withholding_is_not_assessed_again_in_the_run(agent):
    """Content a query-time result does not pass is withheld by policy: the call is not run again for it, and the
    run reuses that judgment instead of assessing the same item again."""
    from indexer.element_types.bundle import element_ref

    from tests.support.security import forget_assessments
    from tests.test_tools import Runner, publish

    document_id = publish(agent, "첫째 문단이다.", "교육혁신 둘째 문단이다.")
    forget_assessments(agent, document_id)  # provided without a record: the query-time exception path
    agent.assessor.marker = "교육혁신"
    second = next(item for item in agent.stores.models.list_elements(document_id, 1).items if "교육혁신" in item.text)
    runner = Runner(agent)
    before = len(agent.assessor.calls)
    first = runner.call("read", {"mode": "view", "element_ref": element_ref(second).to_contract()}).result
    assert first.outcome != "ok" and len(_marked(agent, before, "교육혁신")) == 1
    runner.call("read", {"mode": "view", "element_ref": element_ref(second).to_contract()})
    assert len(_marked(agent, before, "교육혁신")) == 1  # the run's own judgment, not a second model call


def test_r06_an_incomplete_check_is_retryable_only_when_its_error_is(agent, monkeypatch):
    from indexer.contract.errors import ErrorCategory, make_error
    from indexer.element_types.bundle import element_ref

    from tests.support.ingestion import KeywordAssessor
    from tests.support.security import forget_assessments
    from tests.test_tools import Runner, publish

    document_id = publish(agent, "첫째 문단이다.")
    forget_assessments(agent, document_id)
    element = agent.stores.models.list_elements(document_id, 1).items[0]
    runner = Runner(agent)

    def read_with(reply):
        monkeypatch.setattr(KeywordAssessor, "__call__", lambda self, request: reply)
        return runner.call("read", {"mode": "view", "element_ref": element_ref(element).to_contract()}).result

    down = read_with(AssessorReply(status="failed", error=make_error("DEPENDENCY_UNAVAILABLE", "down")))
    assert down.outcome == "partial" and down.error.code == "SECURITY_CHECK_INCOMPLETE" and down.error.retryable
    late = read_with(AssessorReply(status="failed", error=make_error("DEADLINE_EXCEEDED", "late")))
    assert late.outcome == "partial" and late.error.code == "SECURITY_CHECK_INCOMPLETE" and late.error.retryable
    # the retryability is the error's own (#61 review R06-2): a missing model does not get better by retrying
    missing = read_with(AssessorReply(status="no_model", error=make_error(
        "MODEL_UNAVAILABLE", "none", category=ErrorCategory.UNSUPPORTED)))
    assert missing.error.code == "SECURITY_CHECK_INCOMPLETE" and not missing.error.retryable
    assert agent.ingestion.security.state(document_id).approval_state == "not_required"  # nothing recorded


def test_r05_every_check_of_a_run_shares_the_run_deadline(agent, monkeypatch):
    """Pre-provision checks a run makes inside and outside its tool calls (before the answer included) all run
    under the run's absolute deadline."""
    from indexer import deadline

    from tests.support.agent import ask, goal
    from tests.test_tools import publish

    publish(agent, "2024년 교육혁신 사업 예산은 1,200원이다.")
    agent.llm.analysis = {"goals": [goal("교육혁신 사업 예산", terms="교육혁신 사업 예산")]}
    security = agent.ingestion.runtime.security
    original, seen = security.ensure_assessed, []

    def spy(*args, **kwargs):
        seen.append((deadline.remaining() is not None, deadline.model_remaining()))
        return original(*args, **kwargs)
    monkeypatch.setattr(security, "ensure_assessed", spy)
    run = ask(agent, "교육혁신 사업 예산은 얼마인가?")
    assert run.status.value == "completed" and seen
    limit = run.limits.max_wall_time_ms / 1000
    assert any(not inside for inside, _ in seen)  # a check outside any tool call (before the answer)
    assert all(left is not None and 0 < left <= limit for _, left in seen)


# --- R10 ---------------------------------------------------------------------------------------------------------

def test_r10_a_dataset_table_published_before_its_check_items_is_withheld_not_failed(agent):
    """A dataset table element without check items (published before #61) is not provided until its document is
    reprocessed, and reading it does not fail."""
    from indexer.security.elements import element_check_items

    from tests.support.dataset_files import budget_xlsx

    document_id = agent.upload(budget_xlsx(), name="budget.xlsx").document_id
    agent.run()
    table = next(item for item in agent.stores.models.list_elements(document_id, 1, element_type="table").items
                 if item.extension and item.extension.data.get("representation") == "dataset")
    data = {key: value for key, value in table.extension.data.items() if key != "check_items"}
    old = table.model_copy(update={"extension": table.extension.model_copy(update={"data": data})})
    items = element_check_items(old)
    assert items and all(item.content is None for item in items)
    check = agent.ingestion.security.ensure_assessed(document_id, items, "query", context(USER), generation=1,
                                                     run_id="r1")
    assert set(check.statuses) == {"withheld"}
