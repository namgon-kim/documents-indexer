"""Completeness of the document overview path (review R06–R12): the combining always ends, provision is decided
per entry, the overview says what it does not cover, sources are ranges that are read whole, failed reads stay
unchecked, a direct read is judged even after an overview hit, and every named document is read."""
import io
import json
import threading

from docx import Document as DocxDocument
from indexer.contract.capabilities import RepresentationKind
from indexer.contract.model_refs import TaskType
from indexer.contract.tools import OVERVIEW_DOCUMENTS, ReadInput, ToolName
from indexer.contract.values import CharSpan, ElementRange, ElementRef
from indexer.search import overview as overview_module
from indexer.search.overview import INPUT_CHARS, OVERVIEW_SYSTEM, OverviewWriter
from indexer.tools.common import Item, RunScope
from indexer.tools.executor import _filtered_output
from indexer.tools.read import read_elements, read_overview

from tests.support.agent import agent_world, ask, goal, ledger
from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context
from tests.support.models import model
from tests.test_document_overview import FakeSummarizer, _docx, _generated

PARTS = [("추진 배경", "교육 수요가 늘어 교육혁신이 필요하다. " * 90),
         ("세부 과제", "교과목을 개편하고 실습 과정을 늘린다. " * 90),
         ("기대 효과", "취업률이 오르고 지역 산업과 연계된다. " * 90)]


class TailSummarizer(FakeSummarizer):
    """A summary that repeats the end of its input (so a summary of a long text names what its end says); fails
    any input holding `fail_on`."""

    def __init__(self, fail_on: str | None = None):
        super().__init__()
        self.fail_on = fail_on

    def __call__(self, request):
        user = json.loads(request.content)["messages"][-1]["content"]
        if self.fail_on and self.fail_on in user:
            self.inputs.append(user)
            return 400, {"error": {"message": "bad request"}}
        status, reply = super().__call__(request)
        reply["choices"][0]["message"]["content"] += " … " + user.strip()[-40:]
        return status, reply


def _world(request, summarizer=None):
    world = agent_world(request, "memory")
    summarizer, llm = summarizer or TailSummarizer(), world.llm

    def route(http_request):
        system = json.loads(http_request.content)["messages"][0]["content"]
        return summarizer(http_request) if system.startswith("[document_summarization") else llm(http_request)

    world.models.http.handlers["/chat/completions"] = route
    world.models.service.put_model(model("sum-1", "llm", "llm", capabilities=["text_generation"]))
    world.models.service.put_task_default(TaskType.DOCUMENT_SUMMARIZATION, "sum-1", [], ADMIN, None)
    world.summarizer = summarizer
    return world


world = implementations(memory=_world)
failing = implementations(memory=lambda request: _world(request, TailSummarizer(fail_on="실패구간")))


def _publish(w, data: bytes, name: str = "plan.docx") -> str:
    document_id = w.upload(data, name=name, actor=USER).document_id
    w.run()
    return document_id


def _scope(w) -> RunScope:
    snapshot = w.ingestion.search.capture_snapshot(context())
    return RunScope(run_id="r1", snapshot_id=snapshot.snapshot_id, request_context=context(), question="?")


def _entries(w, document_id):
    stores = w.stores
    run = read_overview(stores.models, stores.publication, _scope(w), ReadInput(mode="overview",
                                                                                document_ids=[document_id]))
    return run, run.output["documents"][0]["entries"]


# R06 ------------------------------------------------------------------------------------------------------------

def test_combining_summaries_that_only_fit_one_by_one_ends_and_never_sends_more_than_one_call():
    writer = OverviewWriter(gateway=object(), previous=list)
    sent: list[str] = []

    def generate(kind, system, source, prefix=""):
        sent.append(source)
        return "합친 요약"

    writer._generate = generate
    prefix = "목" * 2300  # a long title and outline
    pieces = [("가" * 3000, []), ("나" * 3000, [])]  # 8,300 characters with the prefix
    result: list = []
    worker = threading.Thread(target=lambda: result.append(writer._combine(
        pieces, prefix, OVERVIEW_SYSTEM, RepresentationKind.DOCUMENT_OVERVIEW)), daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive()  # it ended
    assert result and result[0] is not None and result[0][0] == "합친 요약"
    assert all(len(source) <= INPUT_CHARS for source in sent)
    assert not any(source.startswith(prefix) for source in sent[:-1])  # no title and outline in between


# R07 ------------------------------------------------------------------------------------------------------------

def test_a_withheld_summary_sharing_an_anchor_with_one_that_passed_is_not_kept():
    entry = {"kind": "section_summary", "anchor": "el-1", "text": "", "sources": []}
    output = {"documents": [{"document_id": "d1", "generation": 1, "entries": [
        {**entry, "representation_id": "rep-chunk", "text": "허용된 분할 요약"},
        {**entry, "representation_id": "rep-whole", "text": "거부된 통합 요약"}]}]}
    passed = [Item(evidence=None, content={}, key="rep-chunk")]
    stored = _filtered_output(ToolName.READ, output, passed)
    texts = [item["text"] for item in stored["documents"][0]["entries"]]
    assert texts == ["허용된 분할 요약"]


# R08 ------------------------------------------------------------------------------------------------------------

def test_content_whose_summary_failed_is_not_counted_as_covered_and_is_listed_for_reading(failing):
    parts = [("추진 배경", "교육 수요가 늘어난다. " * 120), ("세부 과제", "실패구간 교과목을 개편한다. " * 110),
             ("기대 효과", "취업률이 오른다. " * 140)]  # three units; the middle one's summary call fails
    document_id = _publish(failing, _docx(parts))
    overview = next(item for item in _generated(failing, document_id)
                    if item.kind == RepresentationKind.DOCUMENT_OVERVIEW)
    elements = failing.stores.models.list_elements(document_id, 1, limit=500).items
    failed = {item.element_id for item in elements if item.text.startswith("실패구간")}
    others = {item.element_id for item in elements if item.text.startswith(("교육 수요", "취업률"))}
    assert failed and not failed & set(overview.element_ids)  # the overview does not claim them
    assert others <= set(overview.element_ids)
    _, entries = _entries(failing, document_id)
    uncovered = next(entry for entry in entries if entry["kind"] == "uncovered")
    assert {source["element_id"] for source in uncovered["sources"]} == failed  # the agent reads them directly


# R09 ------------------------------------------------------------------------------------------------------------

def test_a_long_element_is_pointed_at_by_the_span_its_summary_came_from_and_that_span_is_read_whole(world):
    document = DocxDocument()
    document.add_heading("보고서", level=1)
    document.add_paragraph("서론 문장이다. " * 2400 + "마지막에 핵심결론 문장이 있다.")  # one element, ≈ 20,000 chars
    buffer = io.BytesIO()
    document.save(buffer)
    document_id = _publish(world, buffer.getvalue())
    _, entries = _entries(world, document_id)
    sources = [source for entry in entries if entry["kind"] == "section_summary" for source in entry["sources"]]
    element = next(item for item in world.stores.models.list_elements(document_id, 1, limit=50).items
                   if "핵심결론" in item.text)
    spans = [source["char_span"] for source in sources if source["element_id"] == element.element_id]
    assert any("핵심결론" in element.text[start:end] for start, end in spans)
    start, end = next(span for span in spans if "핵심결론" in element.text[span[0]:span[1]])
    ref = ElementRef(document_id=document_id, generation=1, element_id=element.element_id,
                     element_type=element.element_type,
                     range=ElementRange(kind="char_span", char_span=CharSpan(start=start, end=end)))
    stores = world.stores
    run = read_elements(stores.models, world.agent.deps.executor.datasets, stores.publication, _scope(world),
                        ReadInput(mode="elements", element_refs=[ref]))
    item = run.items[0]
    assert "핵심결론" in item.content["text"] and "핵심결론" in item.evidence.excerpt  # within what the model sees
    assert item.evidence.element_ref.range is not None  # the evidence keeps the span


def test_a_short_document_without_sections_gives_its_overview_sources_to_read(world):
    document = DocxDocument()
    document.add_paragraph("짧은 공지: 다음 주 회의는 화요일 오후 두 시에 연다.")
    buffer = io.BytesIO()
    document.save(buffer)
    document_id = _publish(world, buffer.getvalue())
    _, entries = _entries(world, document_id)
    overview = next(entry for entry in entries if entry["kind"] == "document_overview")
    assert overview["sources"]  # the overview leads to the content it carries as it is


# R10 ------------------------------------------------------------------------------------------------------------

def test_a_source_read_that_fails_for_good_stays_an_unchecked_part_of_the_requirement(world, monkeypatch):
    from indexer.tools import read as read_module
    from indexer.tools.common import fail

    _publish(world, _docx(PARTS))

    def broken(*args, **kwargs):
        raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")

    monkeypatch.setattr(read_module, "read_elements", broken)
    world.llm.analysis = {"goals": [goal("문서의 주요 내용", goal_type="summary", terms="문서 주요 내용")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "이 문서는 무슨 내용이야?")
    data = ledger(world, run.run_id)
    reads = [check for check in data["checks"] if (check["parameters"].get("tool_input") or {}).get("mode") == "elements"]
    assert reads and all(check["state"] == "failed" and check["necessity"] == "required" for check in reads)
    assert data["requirements"][0]["coverage"]["execution"]["state"] != "complete"


def test_an_overview_read_that_fails_for_good_stays_failed_not_set_aside(world, monkeypatch):
    from indexer.tools import read as read_module
    from indexer.tools.common import fail

    _publish(world, _docx(PARTS))

    def broken(*args, **kwargs):
        raise fail("DOCUMENT_NOT_FOUND", "문서를 찾을 수 없습니다.")

    monkeypatch.setattr(read_module, "read_overview", broken)
    world.llm.analysis = {"goals": [goal("문서의 주요 내용", goal_type="summary", terms="문서 주요 내용")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "이 문서는 무슨 내용이야?")
    data = ledger(world, run.run_id)
    overview = next(check for check in data["checks"] if check["check_type"] == "overview_read")
    assert overview["state"] == "failed" and overview["necessity"] == "required"  # not "nothing to check"
    assert data["requirements"][0]["coverage"]["execution"]["state"] != "complete"


# R11 ------------------------------------------------------------------------------------------------------------

def test_content_first_seen_as_an_overview_lead_is_judged_once_it_is_read_directly(world):
    short = [("추진 배경", "교육 수요가 늘어 교육혁신이 필요하다. " * 15),
             ("세부 과제", "교과목을 개편하고 실습 과정을 늘린다. " * 15)]  # short paragraphs: read whole, no span
    for index in range(OVERVIEW_DOCUMENTS + 2):
        body = short if index == 3 else [("메모", f"회의 메모 {index}번. " * 30)]
        world.upload(_docx(body), name=f"doc{index}.docx", actor=USER)
    world.run()
    world.llm.analysis = {"goals": [goal("교육혁신 계획 요약", goal_type="summary", terms="교육혁신 계획")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "교육혁신 계획 요약해 줘")
    data = ledger(world, run.run_id)
    requirement = data["requirements"][0]["requirement_id"]
    found = next(check for check in data["checks"] if "discover=document_overview" in (check["parameters"].get(
        "conditions") or []))
    leads = {(hit["element_ref"]["document_id"], hit["element_ref"]["element_id"]) for call_id in found["tool_call_ids"]
             for hit in world.agent.runs.get_tool_result(run.run_id, call_id)["output"]["hits"]["items"]}
    read = {(ref["document_id"], ref["element_id"]) for check in data["checks"]
            if (check["parameters"].get("tool_input") or {}).get("mode") == "elements"
            for ref in check["parameters"]["tool_input"]["element_refs"] if not ref.get("range")}
    both = leads & read
    assert both  # an element first seen as an overview lead, then read directly
    for item in data["evidence"]:
        ref = item["evidence_ref"].get("element_ref")
        if ref and not ref.get("range") and (ref["document_id"], ref["element_id"]) in both \
                and item["evidence_ref"]["provenance"]["origin"] != "model_generated":
            judged = [entry for entry in item["assessments"] if entry["requirement_id"] == requirement]
            assert any(entry["judged_by"] == "model" for entry in judged)  # no longer held as context


# R12 ------------------------------------------------------------------------------------------------------------

def test_every_document_the_user_names_is_read_five_per_read(world):
    named = [_publish(world, _docx([("메모", f"회의 메모 {index}번. " * 30)]), name=f"doc{index}.docx")
             for index in range(OVERVIEW_DOCUMENTS + 2)]
    world.llm.analysis = {"goals": [goal("각 문서 요약", goal_type="summary", terms="회의 메모")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "이 문서들 요약해 줘", requested_scope={"document_ids": named})
    reads = [check for check in ledger(world, run.run_id)["checks"] if check["check_type"] == "overview_read"]
    covered = [document for check in reads for document in check["parameters"]["tool_input"]["document_ids"]]
    assert covered == named  # all of them, in the order named
    assert all(len(check["parameters"]["tool_input"]["document_ids"]) <= OVERVIEW_DOCUMENTS for check in reads)
    assert not any("discover=document_overview" in (check["parameters"].get("conditions") or [])
                   for check in ledger(world, run.run_id)["checks"])  # no discovery for named documents


def test_overview_module_has_no_fixed_section_or_outline_caps():
    assert not hasattr(overview_module, "MAX_SECTIONS") and not hasattr(overview_module, "OUTLINE_ITEMS")


# R08-1 ----------------------------------------------------------------------------------------------------------

def test_a_failed_chunk_inside_one_section_is_listed_as_uncovered(failing):
    document = DocxDocument()
    document.add_heading("교육혁신 계획", level=1)
    document.add_heading("추진 배경", level=2)
    for index in range(9):  # one section in three chunks of three paragraphs; only the middle chunk fails
        word = "실패구간" if 3 <= index < 6 else f"정상{index}"
        document.add_paragraph(f"{word} 문단: 교육과정 개편의 목표와 운영을 설명한다. " * 70)
    buffer = io.BytesIO()
    document.save(buffer)
    document_id = _publish(failing, buffer.getvalue())
    elements = failing.stores.models.list_elements(document_id, 1, limit=500).items
    failed = {item.element_id for item in elements if item.text.startswith("실패구간")}
    _, entries = _entries(failing, document_id)
    uncovered = next((entry for entry in entries if entry["kind"] == "uncovered"), {"sources": []})
    assert failed == {source["element_id"] for source in uncovered["sources"]}  # the gap inside the section shows
    claimed = {element_id for item in _generated(failing, document_id) for element_id in item.element_ids}
    assert not failed & claimed  # no summary claims the failed chunk's elements


# R09-1 ----------------------------------------------------------------------------------------------------------

def _memo() -> bytes:
    document = DocxDocument()
    document.add_paragraph("공지: 다음 주 회의는 화요일 오후 두 시에 3층 회의실에서 연다.")
    document.add_paragraph("준비물: 지난 분기 실적 자료와 개선 계획 초안.")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


plain = implementations(memory=lambda request: agent_world(request, "memory"))
all_failing = implementations(memory=lambda request: _world(request, TailSummarizer(fail_on="회의")))


def test_without_any_summary_the_overview_read_still_points_at_every_part_of_a_document(plain):
    document_id = _publish(plain, _memo(), name="memo.docx")  # no summarization model, no headings
    _, entries = _entries(plain, document_id)
    elements = plain.stores.models.list_elements(document_id, 1, limit=50).items
    sources = {source["element_id"] for entry in entries for source in entry.get("sources", [])}
    assert sources == {item.element_id for item in elements if item.text.strip()}


def test_when_every_summary_fails_the_overview_read_still_points_at_every_part_of_a_document(all_failing):
    document_id = _publish(all_failing, _memo(), name="memo.docx")
    _, entries = _entries(all_failing, document_id)
    elements = all_failing.stores.models.list_elements(document_id, 1, limit=50).items
    sources = {source["element_id"] for entry in entries for source in entry.get("sources", [])}
    assert sources == {item.element_id for item in elements if item.text.strip()}


# R10-1 ----------------------------------------------------------------------------------------------------------

def _summary_run_with_provision(w, monkeypatch, status: str):
    from indexer.tools import read as read_module
    from indexer.tools.executor import ToolExecutor

    _publish(w, _docx(PARTS))
    flag = {"overview": False}
    original_read, original_assessed = read_module.read_overview, ToolExecutor._assessed

    def read(*args, **kwargs):
        flag["overview"] = True
        return original_read(*args, **kwargs)

    def assessed(self, scope, entries):
        found = original_assessed(self, scope, entries)
        if flag["overview"]:  # the overview read's first entry gets `status`
            flag["overview"] = False
            return {**found, 0: status}
        return found

    monkeypatch.setattr(read_module, "read_overview", read)
    monkeypatch.setattr(ToolExecutor, "_assessed", assessed)
    w.llm.analysis = {"goals": [goal("문서의 주요 내용", goal_type="summary", terms="문서 주요 내용")]}
    w.llm.stance = lambda requirement, text: "supports"
    run = ask(w, "이 문서는 무슨 내용이야?")
    data = ledger(w, run.run_id)
    return next(check for check in data["checks"] if check["check_type"] == "overview_read"), data


def test_an_overview_entry_whose_provision_is_undetermined_does_not_count_as_read(world, monkeypatch):
    overview, data = _summary_run_with_provision(world, monkeypatch, "incomplete")
    assert overview["state"] != "completed"  # the undetermined entry is an unchecked range
    assert overview["performed"]["unprocessed_ranges"]
    assert data["requirements"][0]["coverage"]["execution"]["state"] != "complete"


def test_an_overview_entry_withheld_by_policy_leaves_the_read_complete(world, monkeypatch):
    overview, _ = _summary_run_with_provision(world, monkeypatch, "withheld")
    assert overview["state"] == "completed"  # rightly not provided: nothing left to check


# R13 ------------------------------------------------------------------------------------------------------------

def test_no_model_input_exceeds_the_input_size_even_with_a_long_heading(world):
    heading = "아주 긴 구역 제목 " * 30  # ≈ 300 characters
    document = DocxDocument()
    document.add_heading("교육혁신 계획", level=1)
    document.add_heading(heading, level=2)
    for index in range(40):
        document.add_paragraph(f"{index}번 문단: 교육과정 개편의 목표와 운영 방식을 설명한다. " * 10)
    document.add_paragraph("한 줄로 된 아주 긴 문단 " * 1500)  # one element longer than a call
    buffer = io.BytesIO()
    document.save(buffer)
    _publish(world, buffer.getvalue())
    assert world.summarizer.inputs and max(len(text) for text in world.summarizer.inputs) <= INPUT_CHARS


# R14 ------------------------------------------------------------------------------------------------------------

def test_sub_headings_inside_a_unit_keep_their_place_before_their_content(world):
    document = DocxDocument()
    document.add_heading("1. 지원 정책", level=1)
    document.add_heading("1.1. 지원 대상", level=2)
    document.add_paragraph("- A 기업은 중소 제조 기업이다. " * 8)
    document.add_heading("1.2. 제외 대상", level=2)
    document.add_paragraph("- B 기업은 대기업 계열사이다. " * 8)
    buffer = io.BytesIO()
    document.save(buffer)
    _publish(world, buffer.getvalue())
    section_input = next(text for text in world.summarizer.inputs if "A 기업" in text and "B 기업" in text
                         and "각 부분:" not in text)
    order = [section_input.index(word) for word in ("지원 대상", "A 기업", "제외 대상", "B 기업")]
    assert order == sorted(order)  # each heading stays right before what it heads
