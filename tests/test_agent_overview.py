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
from tests.support.models import model, put_task_default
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
    put_task_default(world.models.service, TaskType.DOCUMENT_SUMMARIZATION, "sum-1", [], ADMIN, None)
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
    assert all(item.evidence.provenance.origin.value == "model_generated" for item in run.items)
    sections = [item.content["section"] for item in run.items[1:]]
    assert all(sections) and len(set(sections)) == 3  # each summary leads to its source section


def test_without_generated_summaries_the_overview_read_gives_the_outline(plain):
    document_id = _publish(plain)
    stores = plain.stores
    run = read_overview(stores.models, stores.publication, _scope(plain),
                        ReadInput(mode="overview", document_ids=[document_id]))
    assert run.outcome == ToolOutcome.OK
    # The top-level outline for orientation, and every part of the document as sources to read (no summary needed).
    assert [item.content["kind"] for item in run.items] == ["outline", "uncovered"]
    assert not any(item.generated for item in run.items) and all(item.context_only for item in run.items)
    content = {item.element_id for item in stores.models.list_elements(document_id, 1, limit=500).items
               if item.element_type.value != "section" and item.text.strip()}
    sources = {source["element_id"] for entry in run.output["documents"][0]["entries"] for source in entry["sources"]}
    assert sources == content


def test_a_summary_goal_reads_the_overview_then_the_sources_it_points_at_and_cites_source_elements(world):
    _publish(world)
    world.llm.analysis = {"goals": [goal("문서의 주요 내용", goal_type="summary", terms="문서 주요 내용")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "이 문서는 무슨 내용이야?")
    assert run.status.value == "completed"
    checks = ledger(world, run.run_id)["checks"]
    overview = [check for check in checks if check["check_type"] == "overview_read"]
    assert len(overview) == 1 and overview[0]["state"] == "completed"
    reads = [check for check in checks if check["check_type"] == "content_read"
             and (check["parameters"].get("tool_input") or {}).get("mode") == "elements"]
    assert reads and all(check["state"] == "completed" for check in reads)
    def span(ref):
        found = (ref.get("range") or {}).get("char_span")
        return (found["start"], found["end"]) if found else ()

    read_ids = {(ref["element_id"], span(ref)) for check in reads
                for ref in check["parameters"]["tool_input"]["element_refs"]}
    stored = world.agent.runs.get_tool_result(run.run_id, overview[0]["tool_call_ids"][0])
    pointed = {(source["element_id"], tuple(source.get("char_span") or ())) for document in stored["output"]["documents"]
               for entry in document["entries"] for source in entry.get("sources", [])}
    assert pointed and pointed == read_ids  # every source every summary points at was read, none left out
    assert not any(check["check_type"] == "ranked_search" and check["parameters"].get("scope") for check in checks)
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


def test_a_large_scope_finds_its_documents_through_their_overviews(world):
    from indexer.agent.selector import DISCOVERY
    from indexer.contract.tools import OVERVIEW_DOCUMENTS

    for index in range(OVERVIEW_DOCUMENTS + 2):
        body = PARTS if index == 3 else [("메모", f"회의 메모 {index}번. " * 30)]
        world.upload(_docx(body), name=f"doc{index}.docx", actor=USER)
    world.run()
    world.llm.analysis = {"goals": [goal("교육혁신 계획 요약", goal_type="summary", terms="교육혁신 계획")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "교육혁신 계획 요약해 줘")
    data = ledger(world, run.run_id)
    found = next(check for check in data["checks"] if DISCOVERY in (check["parameters"].get("conditions") or []))
    assert found["parameters"]["tool_input"]["representation_kinds"] == ["document_overview"]
    hits = [hit for call_id in found["tool_call_ids"]
            for hit in world.agent.runs.get_tool_result(run.run_id, call_id)["output"]["hits"]["items"]]
    assert hits and all(hit["generated"] and hit["representation_kind"] == "document_overview" for hit in hits)
    ranked = list(dict.fromkeys(hit["element_ref"]["document_id"] for hit in hits))
    overview = next(check for check in data["checks"] if check["check_type"] == "overview_read")
    read = overview["parameters"]["tool_input"]["document_ids"]
    assert read == ranked[:OVERVIEW_DOCUMENTS]  # the documents found through their overviews, in rank order


def test_the_models_own_terms_still_search_and_events_carry_only_question_terms(world):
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


def test_sources_the_limits_leave_unread_stay_an_unconfirmed_part_of_the_answer(world):
    from indexer.agent.settings import AgentSettings, default_limits

    _publish(world)
    world.agent.deps.settings = AgentSettings(limits=default_limits().model_copy(update={"max_tool_calls": 2}))
    world.llm.analysis = {"goals": [goal("문서의 주요 내용", goal_type="summary", terms="문서 주요 내용")]}
    world.llm.stance = lambda requirement, text: "supports"
    run = ask(world, "이 문서는 무슨 내용이야?")
    data = ledger(world, run.run_id)
    reads = [check for check in data["checks"] if check["check_type"] == "content_read"
             and (check["parameters"].get("tool_input") or {}).get("mode") == "elements"]
    assert reads and all(check["state"] == "pending" for check in reads)  # the limits came before the reads
    requirement = data["requirements"][0]
    assert requirement["status"] != "satisfied"  # a search alone did not settle a goal about the whole document
    assert requirement["coverage"]["execution"]["state"] != "complete"  # the unread sources show in the coverage
    answer = stored_answer(world, run.run_id)
    assert answer["stop_reason"] == "limit_exhausted"
