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
from indexer.contract.values import ElementPurpose
from indexer.search.overview import GENERATED_KINDS, OverviewWriter
from pptx import Presentation

from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context
from tests.support.models import model, provider, put_task_default
from tests.support.search import ranked, search_world

LONG = "교육과정 개편의 목표와 운영 방식을 설명한다. " * 100  # two of them exceed one summary of the whole


class FakeSummarizer:
    """`/chat/completions` of the summarization model: a summary naming the section it got; counts calls."""

    def __init__(self):
        self.inputs: list[str] = []
        self.analysis = None  # the "language" and "type" the overview reply tells (a dict), or None: a plain reply
        self.fail_on = None   # a section whose text holds this fails

    def __call__(self, request):
        data = json.loads(request.content)
        user = data["messages"][-1]["content"]
        self.inputs.append(user)
        first = user.splitlines()[0]
        kind = "overview" if "overview" in data["messages"][0]["content"] else "section"
        if self.fail_on and kind == "section" and self.fail_on in user:
            return 400, {"error": {"message": "no"}}
        reply = f"{kind} 요약: {first}"
        if kind == "overview" and self.analysis is not None:
            reply = json.dumps({"summary": reply, **self.analysis}, ensure_ascii=False)
        return 200, {"choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
                     "usage": {"total_tokens": 10}}


def _with_summarizer(request, backend):
    world = search_world(request, backend)
    world.summarizer = FakeSummarizer()
    world.models.http.handlers["/chat/completions"] = world.summarizer
    world.models.service.put_provider(provider("sum", data_location="local"), credential=None)
    world.models.service.put_model(model("sum-1", "sum", "llm", capabilities=["text_generation"]))
    put_task_default(world.models.service, TaskType.DOCUMENT_SUMMARIZATION, "sum-1", [], ADMIN, None)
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
    assert all(item.excluded_from_fact_search for item in generated)
    assert all(item.representation_version.startswith("overview-2+" if item.kind == RepresentationKind.DOCUMENT_OVERVIEW
                                                      else "summary-2+") for item in generated)
    # Each points at the content it covers and keeps its section (a hit leads to both).
    stored = {item.element_id: item for item in world.stores.models.list_elements(document_id, 1, limit=500).items}
    assert all(stored[item.section_element_id].element_type.value == "section" for item in sections)
    assert all(stored[element_id].element_type.value != "section" for item in sections for element_id in item.element_ids)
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
    title = world.stores.models.get_overview(document_id, 1).title  # as the index writer gives it
    again = OverviewWriter(world.ingestion.runtime.gateway, lambda: first).write(record, elements, title)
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


def test_a_title_with_line_breaks_is_one_heading_line_and_reuse_keeps_the_summary_as_it_was(world):
    from indexer.search.overview import heading_of

    assert heading_of(["Part one\ncontinued title", " 세부\t과제 "]) == "Part one continued title > 세부 과제"
    document_id = _publish(world, _docx([("추진 배경", LONG), ("세부 과제", LONG)]))
    first = _generated(world, document_id)
    record = world.stores.documents.get_document(document_id).document
    elements = world.stores.models.list_elements(document_id, 1, limit=500).items
    title = world.stores.models.get_overview(document_id, 1).title
    previous = first
    for _ in range(3):  # each round reuses the one before: the texts never grow
        previous = OverviewWriter(world.ingestion.runtime.gateway, lambda items=previous: items).write(
            record, elements, title)
    assert sorted(item.text for item in previous) == sorted(item.text for item in first)


def test_what_was_made_before_a_stop_is_kept_and_reused(world):
    document_id = _publish(world, _docx([("추진 배경", LONG), ("세부 과제", LONG)]))
    record = world.stores.documents.get_document(document_id).document
    elements = world.stores.models.list_elements(document_id, 1, limit=500).items
    kept, calls = [], []

    def checkpoint():  # the job stops before its second call (a pause, a lost lease)
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("stopped")

    writer = OverviewWriter(world.ingestion.runtime.gateway, list, checkpoint, kept.append)
    with pytest.raises(RuntimeError):
        writer.write(record, elements)
    assert len(kept) == 1  # recorded as soon as it was made
    before = len(world.summarizer.inputs)
    OverviewWriter(world.ingestion.runtime.gateway, lambda: kept).write(record, elements)
    assert len(world.summarizer.inputs) == before + 2  # the kept summary is reused: one section and the overview


def test_after_three_failed_calls_in_a_row_the_rest_is_not_attempted(world):
    failed = []

    def down(request):
        failed.append(1)
        return 400, {"error": {"message": "bad request"}}

    world.models.http.handlers["/chat/completions"] = down
    document_id = _publish(world, _docx([(f"구역 {index}", LONG) for index in range(5)]))
    assert _generated(world, document_id) == []
    assert len(failed) == 3  # five sections and an overview to make: three calls, then no more


def _plain_docx(paragraphs: list[str]) -> bytes:
    document = DocxDocument()
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_a_document_without_sections_is_summarized_by_parts_and_none_of_its_text_is_left_out(world):
    paragraphs = [f"{index}번째 문단은 교육과정의 {index}번 주제를 설명한다. " * 30 for index in range(12)]
    document_id = _publish(world, _plain_docx(paragraphs))  # about 12 × 900 characters, no headings
    generated = _generated(world, document_id)
    parts = [item for item in generated if item.kind == RepresentationKind.SECTION_SUMMARY]
    assert len(parts) >= 2  # split to fit the model input, never cut
    covered = {element_id for item in parts for element_id in item.element_ids}
    elements = world.stores.models.list_elements(document_id, 1, limit=500).items
    assert {item.element_id for item in elements if item.text.strip()} <= covered  # every paragraph is in a part
    overview_input = next(text for text in world.summarizer.inputs if "각 부분:" in text)
    assert overview_input.count("section 요약") == len(parts)  # every part summary reached the overview


def test_a_section_larger_than_one_call_is_summarized_by_chunks_then_combined(world):
    document = DocxDocument()
    document.add_heading("교육혁신 계획", level=1)
    document.add_heading("추진 배경", level=2)
    for index in range(40):  # ≈ 16,000 characters in 40 paragraphs
        document.add_paragraph(f"{index}번: 교육과정 개편의 목표와 운영 방식을 설명한다. 실습 비중을 높인다. " * 10)
    buffer = io.BytesIO()
    document.save(buffer)
    document_id = _publish(world, buffer.getvalue())
    sections = [item for item in _generated(world, document_id) if item.kind == RepresentationKind.SECTION_SUMMARY]
    chunks = [item for item in sections if "(1/" in item.text or "(2/" in item.text]
    assert len(chunks) >= 2 and all(len(item.element_ids) >= 1 for item in chunks)
    assert any(text.startswith("교육혁신 계획 > 추진 배경\nsection 요약") for text in world.summarizer.inputs)  # combine
    assert all(len(text) <= 8100 for text in world.summarizer.inputs)  # no call above the input size


def test_a_summary_recorded_before_a_stop_stays_indexed_after_a_retry_that_makes_none(world):
    from indexer.contract.capabilities import SearchChannel

    gateway = world.ingestion.runtime.gateway
    holder: list[str] = []

    def first_then_pause(request):  # the first summary is made, then the document is paused mid-publication
        reply = world.summarizer(request)
        world.ingestion.control.pause(context(USER), holder[0])
        return reply

    world.models.http.handlers["/chat/completions"] = first_then_pause
    holder.append(world.upload(_docx([("추진 배경", LONG), ("세부 과제", LONG)]), name="plan.docx",
                               actor=USER).document_id)
    world.run()
    document_id = holder[0]
    assert world.stores.documents.get_processing_state(document_id).pause is not None
    # The summarization model is gone when the job resumes: the retry makes no summary at all.
    decide = gateway.decide
    gateway.decide = lambda call: (_ for _ in ()).throw(LookupError("unset")) \
        if call.task_type == TaskType.DOCUMENT_SUMMARIZATION else decide(call)
    world.ingestion.control.resume(context(USER), document_id)
    world.run()
    assert world.stores.documents.get_processing_state(document_id).phase.value == "basic_published"
    manifest = next(item for item in world.stores.publication.list_for_document(document_id)
                    if item.status == PublicationStatus.ACTIVE)
    members = world.stores.publication.list_memberships(manifest.publication_id)
    kinds = {item.kind for item in world.stores.publication.get_representations(
        [member.representation_id for member in members]).values()}
    assert RepresentationKind.SECTION_SUMMARY in kinds  # recorded before the stop, still a member
    channel = next(item for item in manifest.channels if item.channel == SearchChannel.LEXICAL)
    assert channel.state == "ready" and channel.item_count == len(members)  # every member is indexed


# --- the language and the type of the document, from the overview call (#58) ----------------------------------------


def _document(w, document_id):
    return w.stores.documents.get_document(document_id).document


def _overview_of(w, document_id):
    return w.stores.models.get_overview(document_id, w.stores.models.generation_state(document_id).active_generation)


def _overviews(w, document_id):
    return [item for item in _generated(w, document_id) if item.kind == RepresentationKind.DOCUMENT_OVERVIEW]


SECTIONS = [("추진 배경", LONG), ("세부 과제", LONG)]


def test_the_overview_call_tells_the_language_and_the_type_of_the_document(world):
    world.summarizer.analysis = {"language": "ko", "type": "계획서"}
    document_id = _publish(world, _docx(SECTIONS))
    assert _document(world, document_id).language == "ko"
    assert _overview_of(world, document_id).semantic_type == "계획서"
    [overview] = _overviews(world, document_id)
    assert overview.text.startswith("overview 요약") and "언어:" not in overview.text  # the summary only


def test_the_analysis_is_recorded_with_the_overview_it_came_with_and_with_no_other_representation(world):
    world.summarizer.analysis = {"language": "ko", "type": "계획서"}
    document_id = _publish(world, _docx(SECTIONS))
    manifest = next(item for item in world.stores.publication.list_for_document(document_id)
                    if item.status == PublicationStatus.ACTIVE)
    told = {member.representation_id: (member.language, member.semantic_type)
            for member in world.stores.publication.list_memberships(manifest.publication_id)}
    [overview] = _overviews(world, document_id)
    assert told[overview.representation_id] == ("ko", "계획서")
    assert [value for key, value in told.items() if key != overview.representation_id
            and value != (None, None)] == []  # not on the sections' summaries or the elements


@pytest.mark.parametrize("analysis", [
    None,                                                          # a plain reply: the overview, nothing told
    {"language": None, "type": None},                              # the call could not tell
    {"language": "한국어", "type": None}, {"language": "en or ko", "type": None}, {"language": "en-a", "type": ""},
    {"language": 3, "type": ["보고서"]},                              # not strings
])
def test_what_the_call_does_not_tell_or_tells_as_no_value_leaves_the_document_empty(world, analysis):
    world.summarizer.analysis = analysis
    document_id = _publish(world, _docx(SECTIONS))
    assert _document(world, document_id).language is None
    assert _overview_of(world, document_id).semantic_type is None
    assert _overviews(world, document_id)[0].text.startswith("overview 요약")


def test_the_model_judges_the_language_and_the_code_is_only_checked_for_its_shape(world):
    """No list of languages decides what the document is written in: a language no table of ours holds is kept."""
    world.summarizer.analysis = {"language": "ast", "type": "일지"}
    document_id = _publish(world, _docx(SECTIONS))
    assert _document(world, document_id).language == "ast"
    assert _overview_of(world, document_id).semantic_type == "일지"


def test_what_the_model_left_null_is_not_decided_again_from_the_text_of_the_summary(world):
    """The answer is kept as the structure it was told in: a line of the summary that reads like a language or a type
    is the summary's text, not what the call told of the document."""
    original = world.summarizer.__call__

    def tells_null(request):
        status, body = original(request)
        if "overview" in json.loads(request.content)["messages"][0]["content"]:
            body["choices"][0]["message"]["content"] = json.dumps(
                {"summary": "개요입니다.\n언어: en\n유형: 보고서", "language": None, "type": None}, ensure_ascii=False)
        return status, body
    world.models.http.handlers["/chat/completions"] = tells_null
    document_id = _publish(world, _docx(SECTIONS))
    assert _document(world, document_id).language is None and _overview_of(world, document_id).semantic_type is None
    assert _overviews(world, document_id)[0].text.endswith("유형: 보고서")  # the summary as it was written


def test_an_answer_object_without_a_summary_is_no_overview_and_tells_nothing(world):
    original = world.summarizer.__call__

    def no_summary(request):
        status, body = original(request)
        if "overview" in json.loads(request.content)["messages"][0]["content"]:
            body["choices"][0]["message"]["content"] = json.dumps(
                {"summary": None, "language": "ko", "type": "보고서"}, ensure_ascii=False)
        return status, body
    world.models.http.handlers["/chat/completions"] = no_summary
    document_id = _publish(world, _docx(SECTIONS))
    assert not _overviews(world, document_id)  # the object is not indexed as an overview
    assert _document(world, document_id).language is None and _overview_of(world, document_id).semantic_type is None


def test_an_overview_that_leaves_content_out_tells_nothing_of_the_document(world):
    """The Korean sections failed and only an English appendix was summarized: that is not the document's language."""
    world.summarizer.analysis = {"language": "en", "type": "appendix"}
    world.summarizer.fail_on = "추진 배경"
    document_id = _publish(world, _docx([("추진 배경", LONG), ("세부 과제", LONG), ("붙임", "Appendix. " * 60)]))
    [overview] = _overviews(world, document_id)
    assert len(overview.element_ids) < len(world.stores.models.list_elements(document_id, 1, limit=500).items)
    assert _document(world, document_id).language is None
    assert _overview_of(world, document_id).semantic_type is None


def test_a_document_without_a_summarization_model_has_neither(plain):
    document_id = _publish(plain, _docx([("추진 배경", LONG)]))
    assert _document(plain, document_id).language is None and _overview_of(plain, document_id).semantic_type is None


def test_a_reprocess_keeps_the_analysis_of_a_reused_overview(world):
    world.summarizer.analysis = {"language": "ko", "type": "계획서"}
    document_id = _publish(world, _docx(SECTIONS))
    calls = len(world.summarizer.inputs)
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.run()
    assert len(world.summarizer.inputs) == calls  # the same input: reused, no call
    assert _document(world, document_id).language == "ko"
    assert _overview_of(world, document_id).semantic_type == "계획서"


def test_a_published_generation_is_not_completed_again(world):
    from indexer.store.errors import StoreError
    world.summarizer.analysis = {"language": "ko", "type": "계획서"}
    document_id = _publish(world, _docx(SECTIONS))
    generation = world.stores.models.generation_state(document_id).active_generation
    world.stores.models.complete_overview(document_id, generation, "계획서")  # the same value: nothing
    with pytest.raises(StoreError) as caught:
        world.stores.models.complete_overview(document_id, generation, "보고서")
    assert caught.value.code == "GENERATION_NOT_PREPARING"
    assert _overview_of(world, document_id).semantic_type == "계획서"


def test_a_publication_that_does_not_commit_leaves_the_language_and_the_type_as_they_were(world, monkeypatch,
                                                                                         tmp_path):
    """The analysis is written in the publication's transaction: a commit that is refused takes it back."""
    from indexer.ingestion.routes import local
    from indexer.ingestion.workers import local_reading
    from indexer.store.errors import StoreError
    world.summarizer.analysis = {"language": "ko", "type": "계획서"}
    document_id = _publish(world, _docx(SECTIONS))
    other = tmp_path / "other.docx"
    other.write_bytes(_docx([("다른 배경", LONG * 2), ("다른 과제", LONG)]))
    world.summarizer.analysis = {"language": "en", "type": "보고서"}
    monkeypatch.setattr(local_reading, "read_local", lambda path, fmt, reading=None: local.read_local(other, fmt))

    def refused(*args, **kwargs):
        raise StoreError("DOCUMENT_PAUSED", "paused")
    monkeypatch.setattr(world.stores.publication, "commit", refused)
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.run()
    assert _document(world, document_id).language == "ko"
    assert _overview_of(world, document_id).semantic_type == "계획서"
    latest = world.stores.models.generation_state(document_id).latest_generation
    assert world.stores.models.get_overview(document_id, latest).semantic_type is None  # taken back with it


@pytest.mark.parametrize("reply,expected", [
    ('{"summary": "요약입니다.", "language": "ko", "type": "계약서"}', ("요약입니다.", "ko", "계약서")),
    ('```json\n{"summary": "요약", "language": "zh-hant-tw", "type": null}\n```', ("요약", "zh-Hant-TW", None)),
    ('{"summary": "요약", "language": "fr_ca"}', ("요약", None, None)),             # a tag has hyphens
    ('{"summary": "요약", "language": "ast", "type": "문서"}', ("요약", "ast", "문서")),
    ('{"summary": "요약", "language": "en-a", "type": ""}', ("요약", None, None)),
    ('{"summary": "요약", "language": "en 또는 ko", "type": 3}', ("요약", None, None)),
    ("요약입니다.\n언어: ko", ("요약입니다.\n언어: ko", None, None)),               # not the object asked for: no value
    ('{"language": "ko", "type": "보고서"}', (None, None, None)),                   # the object has no summary: a failure
    ('{"summary": null, "language": "ko", "type": "보고서"}', (None, None, None)),
    ('{"summary": "  ", "language": "ko"}', (None, None, None)),
    ('{"summary": "개요입니다. 이어지는 문장', (None, None, None)),               # cut off: a failed answer, not an overview
    ('```json\n{"summary": "개요", "language": "ko"', (None, None, None)),
    ('{"summary": "개요입니다.", "language": }', (None, None, None)),
])
def test_the_reply_is_read_as_the_object_asked_for_and_only_the_shape_of_a_code_is_checked(reply, expected):
    from indexer.search.overview import read_reply
    body, analysis = read_reply(reply)
    assert (body, analysis.language, analysis.semantic_type) == expected


def test_the_analysis_of_a_publication_with_several_overviews_is_what_they_all_tell():
    from indexer.search.overview import OverviewAnalysis, agreed
    ko, other, none = OverviewAnalysis("ko", "계획서"), OverviewAnalysis("en", "계획서"), OverviewAnalysis()
    assert agreed([ko, ko]) == ko
    assert agreed([ko, none]) == ko  # one that tells nothing does not disagree
    assert agreed([ko, other]) == OverviewAnalysis(None, "계획서")  # they differ on the language: none
    assert agreed([]) == none


def test_a_representation_and_its_analysis_are_one_choice_from_the_first_publication_in_the_order_of_preference():
    """The order is this publication, then the latest earlier ones: the first one that holds the representation gives
    both the overview and its analysis, null included, whatever an older publication holds."""
    from types import SimpleNamespace

    from indexer.search.indexing import IndexWriter, _first_told
    from indexer.search.overview import OverviewAnalysis
    item = SimpleNamespace(representation_id="r1")
    members = {"latest": [SimpleNamespace(representation_id="r1", language="ko", semantic_type="계획서")],
               "older": [SimpleNamespace(representation_id="r1", language=None, semantic_type=None)]}
    store = SimpleNamespace(list_memberships=lambda publication_id: members[publication_id],
                            representations_of_kinds=lambda publication_id, kinds: [item])

    def pairs(order):
        fake = SimpleNamespace(publication=store, _earlier=lambda manifest: [SimpleNamespace(publication_id=name)
                                                                             for name in order])
        return IndexWriter._earlier_generated(fake, None)
    assert _first_told(pairs(["latest", "older"])) == {"r1": OverviewAnalysis("ko", "계획서")}
    assert _first_told(pairs(["older", "latest"])) == {"r1": OverviewAnalysis()}  # null of the first one found stands


def test_the_overview_reused_for_an_input_is_the_first_found_not_the_oldest():
    from types import SimpleNamespace

    from indexer.search.overview import first_by_version
    newer = SimpleNamespace(representation_version="v", text="newer")
    older = SimpleNamespace(representation_version="v", text="older")
    assert first_by_version([newer, older])["v"] is newer


def test_a_notice_heading_reaches_neither_a_summary_nor_the_search_text(world):
    """A slide's number is the system's label (`Element.purpose`): its content stays under it, without its words."""
    deck = Presentation()
    for body in (LONG, "짧은 메모"):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, 100000, 100000).text_frame.text = body
    buffer = io.BytesIO()
    deck.save(buffer)
    document_id = world.upload(buffer.getvalue(), name="deck.pptx", actor=USER).document_id
    world.run()
    elements = {item.element_id: item for item in world.stores.models.list_elements(document_id, 1, limit=500).items}
    slides = [item for item in elements.values() if item.purpose == ElementPurpose.NOTICE]
    assert len(slides) == 2 and all(item.element_type.value == "section" for item in slides)
    assert all(elements[item.parent_element_id] in slides
               for item in elements.values() if item.purpose == ElementPurpose.CONTENT and item.parent_element_id)
    assert world.summarizer.inputs and not [text for text in world.summarizer.inputs if "슬라이드" in text]
    manifest = next(item for item in world.stores.publication.list_for_document(document_id)
                    if item.status == PublicationStatus.ACTIVE)
    ids = [item.representation_id for item in world.stores.publication.list_memberships(manifest.publication_id)]
    assert not [item.text for item in world.stores.publication.get_representations(ids).values()
                if "슬라이드" in item.text]
