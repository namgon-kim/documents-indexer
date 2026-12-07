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
