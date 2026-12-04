"""Goals about whole documents read the generated overview first, then search inside each listed section; the
answer's evidence still comes from source elements (contract 6.4 `overview` read, 7.4 `overview_read`; structure
4장 검색 단위). Fake LLM and fake summarization model behind the real gateway; memory stores."""
import json

from indexer.contract.capabilities import RepresentationKind
from indexer.contract.model_refs import TaskType
from indexer.contract.tools import ReadInput, ToolOutcome
from indexer.tools.common import RunScope
from indexer.tools.read import read_overview

from tests.support.agent import agent_world, ask, goal, ledger, stored_answer
from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context
from tests.support.models import model
from tests.support.search import search_world
from tests.test_document_overview import FakeSummarizer, _docx

PARTS = [("추진 배경", "교육 수요가 늘어 교육혁신이 필요하다. " * 90),
         ("세부 과제", "교과목을 개편하고 실습 과정을 늘린다. " * 90),
         ("기대 효과", "취업률이 오르고 지역 산업과 연계된다. " * 90)]


def _overview_world(request):
    world = agent_world(request, "memory")
    summarizer, llm = FakeSummarizer(), world.llm

    def route(http_request):
        system = json.loads(http_request.content)["messages"][0]["content"]
        return summarizer(http_request) if system.startswith("[document_summarization") else llm(http_request)

    world.models.http.handlers["/chat/completions"] = route
    world.models.service.put_model(model("sum-1", "llm", "llm", capabilities=["text_generation"]))
    world.models.service.put_task_default(TaskType.DOCUMENT_SUMMARIZATION, "sum-1", [], ADMIN, None)
    world.summarizer = summarizer
    return world


world = implementations(memory=_overview_world)
plain = implementations(memory=lambda request: search_world(request, "memory"))


def _publish(w) -> str:
    document_id = w.upload(_docx(PARTS), name="plan.docx", actor=USER).document_id
    w.run()
    return document_id


def _scope(w) -> RunScope:
    snapshot = w.ingestion.search.capture_snapshot(context())
    return RunScope(run_id="r1", snapshot_id=snapshot.snapshot_id, request_context=context(), question="?")


def test_an_overview_read_gives_the_generated_summaries_as_context_with_their_sections(world):
    document_id = _publish(world)
    stores = world.stores
    run = read_overview(stores.models, stores.publication, _scope(world),
                        ReadInput(mode="overview", document_ids=[document_id]))
    assert run.outcome == ToolOutcome.OK
    kinds = [item.content["kind"] for item in run.items]
    assert kinds[0] == RepresentationKind.DOCUMENT_OVERVIEW.value
    assert kinds.count(RepresentationKind.SECTION_SUMMARY.value) == 3
    assert all(item.generated and item.context_only for item in run.items)  # never evidence of its own
    assert all(item.evidence.provenance.origin.value == "model_generated" and item.assess for item in run.items)
    sections = [item.content["section"] for item in run.items[1:]]
    assert all(sections) and len(set(sections)) == 3  # each summary leads to its source section


def test_without_generated_summaries_the_overview_read_gives_the_outline(plain):
    document_id = _publish(plain)
    stores = plain.stores
    run = read_overview(stores.models, stores.publication, _scope(plain),
                        ReadInput(mode="overview", document_ids=[document_id]))
    assert run.outcome == ToolOutcome.OK
    assert [item.content["kind"] for item in run.items] == ["outline"]  # the document's top-level section
    assert not any(item.generated for item in run.items) and all(item.context_only for item in run.items)


def test_a_summary_goal_reads_the_overview_then_searches_each_section_and_cites_source_elements(world):
    _publish(world)
    world.llm.analysis = {"goals": [goal("문서의 주요 내용", goal_type="summary", terms="문서 주요 내용")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "이 문서는 무슨 내용이야?")
    assert run.status.value == "completed"
    checks = ledger(world, run.run_id)["checks"]
    overview = [check for check in checks if check["check_type"] == "overview_read"]
    assert len(overview) == 1 and overview[0]["state"] == "completed"
    inside = [check for check in checks if check["check_type"] == "ranked_search" and check["parameters"].get("scope")]
    assert len(inside) == 3 and all(check["state"] == "completed" for check in inside)
    answer = stored_answer(world, run.run_id)
    assert answer["answer_status"] == "answered" and answer["citations"]
    # The evidence is the source text: no citation rests on a generated summary.
    assert all(citation["evidence_ref"]["provenance"]["origin"] != "model_generated" for citation in answer["citations"])
    cited = " ".join(citation["evidence_ref"].get("excerpt", "") for citation in answer["citations"])
    assert "교육 수요" in cited and "교과목" in cited and "취업률" in cited  # every part of the document


def test_a_lookup_goal_does_not_read_the_overview(world):
    _publish(world)
    world.llm.analysis = {"goals": [goal("교과목 개편 내용", terms="교과목 개편")]}
    run = ask(world, "교과목은 어떻게 개편해?")
    checks = ledger(world, run.run_id)["checks"]
    assert not any(check["check_type"] == "overview_read" for check in checks)
    assert not any(check["parameters"].get("scope") for check in checks if check["check_type"] == "ranked_search")


def test_a_large_scope_reads_the_overview_of_the_documents_its_search_ranked(world):
    from indexer.contract.tools import OVERVIEW_DOCUMENTS

    for index in range(OVERVIEW_DOCUMENTS + 2):
        body = PARTS if index == 3 else [("메모", f"회의 메모 {index}번. " * 30)]
        world.upload(_docx(body), name=f"doc{index}.docx", actor=USER)
    world.run()
    world.llm.analysis = {"goals": [goal("교육혁신 추진 배경", goal_type="summary", terms="교육혁신 추진 배경")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "교육혁신 계획 요약해 줘")
    data = ledger(world, run.run_id)
    overview = next(check for check in data["checks"] if check["check_type"] == "overview_read")
    read = overview["parameters"]["tool_input"]["document_ids"]
    found = {item["evidence_ref"]["document_ids"][0] for item in data["evidence"]
             if item.get("tool_call_id") in next(check for check in data["checks"] if check["check_type"]
                                                == "ranked_search" and not check["parameters"].get("scope"))["tool_call_ids"]}
    assert read and set(read) <= found and len(read) <= OVERVIEW_DOCUMENTS  # what the search ranked, not by id


def test_section_searches_leave_room_for_the_models_own_terms_and_events_carry_only_question_terms(world):
    _publish(world)
    world.llm.analysis = {"goals": [goal("문서의 주요 내용", goal_type="summary", terms="문서 주요 내용")]}
    world.llm.stance = lambda requirement, text: "irrelevant"  # the overview path answers nothing
    world.llm.terms = lambda user: ["증거에서 읽은 말"]
    run = ask(world, "이 문서는 무슨 내용이야?")
    checks = ledger(world, run.run_id)["checks"]
    assert any(check["check_type"] == "ranked_search" and check["parameters"]["terms"] == ["증거에서 읽은 말"]
               for check in checks)
    events = world.agent.runs.list_events(run.run_id, 0) if hasattr(world.agent.runs, "list_events") else []
    actions = [event.data for event in events if event.event == "run.action"]
    assert actions and not any("증거에서 읽은 말" in (data.get("terms") or []) for data in actions)


def test_a_withheld_overview_entry_leaves_no_text_in_the_stored_result(world):
    from indexer.contract.tools import ToolName
    from indexer.tools.executor import _filtered_output

    document_id = _publish(world)
    stores = world.stores
    run = read_overview(stores.models, stores.publication, _scope(world),
                        ReadInput(mode="overview", document_ids=[document_id]))
    passed = run.items[:1]  # only the document overview passed provision
    stored = _filtered_output(ToolName.READ, run.output, passed)
    entries = stored["documents"][0]["entries"]
    assert [entry["kind"] for entry in entries] == ["document_overview"]
    assert all(entry["text"] not in str(stored) for entry in run.output["documents"][0]["entries"][1:])
