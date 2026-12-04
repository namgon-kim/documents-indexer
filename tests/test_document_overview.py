"""Generated representations of a publication (`section_summary`, `document_overview`; contract 5.1, 2.10) on the
real model gateway with a fake summarization model: made from the document's own structure, never fact evidence,
reused for the same input, and absent when no model is set."""
import io
import json

import pytest
from docx import Document as DocxDocument
from indexer.contract.capabilities import RepresentationKind
from indexer.contract.model_refs import TaskType
from indexer.contract.publication import PublicationStatus
from indexer.search.overview import GENERATED_KINDS, OverviewWriter

from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context
from tests.support.models import model, provider
from tests.support.search import ranked, search_world

LONG = "교육과정 개편의 목표와 운영 방식을 설명한다. " * 100  # two of them exceed one summary of the whole


class FakeSummarizer:
    """`/chat/completions` of the summarization model: a summary naming the section it got; counts calls."""

    def __init__(self):
        self.inputs: list[str] = []

    def __call__(self, request):
        data = json.loads(request.content)
        user = data["messages"][-1]["content"]
        self.inputs.append(user)
        first = user.splitlines()[0]
        kind = "overview" if "overview" in data["messages"][0]["content"] else "section"
        return 200, {"choices": [{"message": {"content": f"{kind} 요약: {first}"}, "finish_reason": "stop"}],
                     "usage": {"total_tokens": 10}}


def _with_summarizer(request, backend):
    world = search_world(request, backend)
    world.summarizer = FakeSummarizer()
    world.models.http.handlers["/chat/completions"] = world.summarizer
    world.models.service.put_provider(provider("sum", data_location="local"), credential=None)
    world.models.service.put_model(model("sum-1", "sum", "llm", capabilities=["text_generation"]))
    world.models.service.put_task_default(TaskType.DOCUMENT_SUMMARIZATION, "sum-1", [], ADMIN, None)
    return world


world = implementations(memory=lambda request: _with_summarizer(request, "memory"),
                        postgres=lambda request: _with_summarizer(request, "postgres"))
plain = implementations(memory=lambda request: search_world(request, "memory"),
                        postgres=lambda request: search_world(request, "postgres"))


def _docx(sections: list[tuple[str, str]]) -> bytes:
    document = DocxDocument()
    document.add_heading("교육혁신 계획", level=1)
    for heading, text in sections:
        document.add_heading(heading, level=2)
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _publish(w, data: bytes) -> str:
    document_id = w.upload(data, name="plan.docx", actor=USER).document_id
    w.run()
    return document_id


def _generated(w, document_id):
    manifest = next(item for item in w.stores.publication.list_for_document(document_id)
                    if item.status == PublicationStatus.ACTIVE)
    ids = [item.representation_id for item in w.stores.publication.list_memberships(manifest.publication_id)]
    return [item for item in w.stores.publication.get_representations(ids).values() if item.kind in GENERATED_KINDS]


def test_sections_with_enough_content_and_the_document_get_generated_representations_kept_out_of_fact_search(world):
    document_id = _publish(world, _docx([("추진 배경", LONG), ("세부 과제", LONG), ("붙임", "짧은 메모")]))
    generated = _generated(world, document_id)
    sections = [item for item in generated if item.kind == RepresentationKind.SECTION_SUMMARY]
    overviews = [item for item in generated if item.kind == RepresentationKind.DOCUMENT_OVERVIEW]
    assert len(overviews) == 1
    # Chosen by the size of their content, not by a kind of document: the top section holds every sub-section and
    # is too large to summarize whole, so its two long sub-sections are summarized and the short one is not.
    headings = sorted(item.text.splitlines()[0] for item in sections)
    assert headings == ["교육혁신 계획 > 세부 과제", "교육혁신 계획 > 추진 배경"]
    assert all(item.excluded_from_fact_search and item.representation_version.startswith("summary-1+")
               for item in generated)
    assert all(item.section_element_id == item.element_ids[0] for item in sections)  # a hit leads to the section
    assert overviews[0].text.startswith("overview 요약")

    snapshot = world.ingestion.search.capture_snapshot(context())
    default = world.ingestion.search.search(ranked(snapshot, "요약 추진 배경"))
    assert not any(hit.generated for hit in default.hits.items)  # never in a fact search
    asked = world.ingestion.search.search(ranked(snapshot, "요약 추진 배경", representation_kinds=[
        "section_summary", "document_overview"]))
    assert asked.hits.items and all(hit.generated for hit in asked.hits.items)
    assert {hit.representation_kind for hit in asked.hits.items} <= GENERATED_KINDS


def test_the_same_input_is_not_sent_to_the_model_again(world):
    document_id = _publish(world, _docx([("추진 배경", LONG), ("세부 과제", LONG)]))
    first = _generated(world, document_id)
    calls = len(world.summarizer.inputs)
    assert calls == len(first)
    record = world.stores.documents.get_document(document_id).document
    elements = world.stores.models.list_elements(document_id, 1, limit=500).items
    again = OverviewWriter(world.ingestion.runtime.gateway, lambda: first).write(record, elements)
    assert len(world.summarizer.inputs) == calls  # every input already summarized: reused, no call
    assert {item.representation_id for item in again} == {item.representation_id for item in first}


def test_a_section_small_enough_is_summarized_whole(world):
    document_id = _publish(world, _docx([("추진 배경", LONG[:600]), ("세부 과제", LONG[:600])]))
    sections = [item for item in _generated(world, document_id) if item.kind == RepresentationKind.SECTION_SUMMARY]
    assert [item.text.splitlines()[0] for item in sections] == ["교육혁신 계획"]


def test_without_a_summarization_model_nothing_is_generated(plain):
    document_id = _publish(plain, _docx([("추진 배경", LONG)]))
    assert _generated(plain, document_id) == []


def test_a_failing_call_skips_only_that_summary(world):
    world.models.http.handlers["/chat/completions"] = lambda request: (400, {"error": {"message": "bad request"}})
    document_id = _publish(world, _docx([("추진 배경", LONG)]))
    assert _generated(world, document_id) == []
    assert world.stores.documents.get_processing_state(document_id).phase.value == "basic_published"


def test_generated_kinds_are_the_contract_kinds():
    assert GENERATED_KINDS == {RepresentationKind.SECTION_SUMMARY, RepresentationKind.DOCUMENT_OVERVIEW}
    with pytest.raises(ValueError):
        RepresentationKind("summary")
