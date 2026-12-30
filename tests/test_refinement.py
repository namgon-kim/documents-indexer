"""Unresolved items and their review (contract 3.16): a fake model answers the batched questions."""
import json

import pytest
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.model_refs import TaskType
from indexer.element_types import default_registry
from indexer.element_types.represent import represent_elements
from indexer.ingestion import refinement
from indexer.ingestion.errors import IngestionError

from tests.support.contract_suite import implementations
from tests.support.ingestion import USER, context, memory_world, pdf_bytes, postgres_world

world = implementations(memory=memory_world, postgres=postgres_world)


class Reviewer:
    """Wraps the fake gateway: review calls are answered by `answer(item)`, everything else passes through."""

    def __init__(self, w, answer):
        w.whole_by_default = False  # pages are read from their text layer: stage b applies (3.16)
        self.gateway, self.answer, self.asked = w.ingestion.runtime.gateway, answer, []
        w.ingestion.runtime.gateway = self

    def __getattr__(self, name):
        return getattr(self.gateway, name)

    def decide(self, call):
        if call.task_type in (TaskType.IMAGE_REVIEW, TaskType.TEXT_REVIEW):
            return call.task_type
        return self.gateway.decide(call)

    def run(self, decision, call, operation):
        if decision not in (TaskType.IMAGE_REVIEW, TaskType.TEXT_REVIEW):
            return self.gateway.run(decision, call, operation)
        outer = self

        class Adapter:
            def complete(self, payload, *, timeout):
                content = payload["messages"][-1]["content"]
                text = content[0]["text"] if isinstance(content, list) else content
                items = json.loads(text)["items"]
                outer.asked.append((decision, [item["kind"] for item in items]))
                answers = [{"item_id": item["item_id"], **outer.answer(item)} for item in items]
                return {"choices": [{"message": {"content": json.dumps({"answers": answers})}}]}

        value = operation(Adapter())

        class Result:
            pass

        result = Result()
        result.value = value
        return result


def _jobs(w, document_id, kind):
    return [job for job in w.stores.jobs.list_for_document(document_id) if job.job.job_kind == kind]


def _elements(w, document_id):
    generation = w.stores.publication.generation_state(document_id).active_generation
    return w.stores.models.list_elements(document_id, generation).items


def _join_lines(item):
    if item["kind"] == "line_break":
        return {"verdict": "corrected", "value": item["text"].replace("\n", " ")}
    return {"verdict": "continues", "value": "space"}


def _run_b(w, document_id):
    w.ingestion.control.refine(context(USER), document_id, stages=["b"])
    w.run()


def _published(w, *pages):
    document_id = w.upload(pdf_bytes(*pages), name="p.pdf").document_id
    w.run()
    return document_id


def test_items_are_kept_but_not_asked_when_no_stage_is_on(world):
    reviewer = Reviewer(world, _join_lines)
    document_id = _published(world, "the sentence goes", "on over here")
    state = world.ingestion.control.refinement(context(USER), document_id)
    assert not _jobs(world, document_id, JobKind.REFINE_REGION) and not reviewer.asked
    b = next(stage for stage in state["stages"] if stage["stage"] == "b")
    assert b["state"] == "not_run" and b["item_counts"]["open"] >= 1


def test_quality_improvement_joins_text_across_pages_in_one_call(world):
    reviewer = Reviewer(world, _join_lines)
    document_id = _published(world, "the sentence goes", "on over here")
    before = [element.element_id for element in _elements(world, document_id)]
    _run_b(world, document_id)
    assert len(reviewer.asked) == 1 and reviewer.asked[0][0] == TaskType.TEXT_REVIEW
    assert [element.element_id for element in _elements(world, document_id)] == before  # citations stay apart
    generation = world.stores.publication.generation_state(document_id).active_generation
    relations = world.stores.models.list_relations(document_id, generation)
    joined = represent_elements(_elements(world, document_id), default_registry().get, relations)
    assert any(len(item.element_ids) == 2 and "goes on over" in item.text for item in joined)
    state = world.ingestion.control.refinement(context(USER), document_id)
    assert next(stage for stage in state["stages"] if stage["stage"] == "b")["state"] == "completed"
    _run_b(world, document_id)
    assert len(reviewer.asked) == 1  # an answered item is not asked again


def test_a_line_break_answer_that_changes_words_is_not_applied(world):
    def rewrite(item):
        return {"verdict": "corrected", "value": "something else entirely"} if item["kind"] == "line_break" \
            else {"verdict": "separate"}

    Reviewer(world, rewrite)
    document_id = _published(world, "first\nsecond")
    before = [element.text for element in _elements(world, document_id)]
    generation = world.stores.publication.generation_state(document_id).active_generation
    _run_b(world, document_id)
    assert [element.text for element in _elements(world, document_id)] == before
    assert world.stores.publication.generation_state(document_id).active_generation == generation


def test_a_selection_given_at_upload_publishes_the_reviewed_generation(world):
    from indexer.contract.review import RefinementSelection

    Reviewer(world, _join_lines)
    document_id = world.upload(pdf_bytes("first\nsecond"), name="p.pdf",
                               refinement=RefinementSelection(a=False, b=True)).document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert [job.status for job in _jobs(world, document_id, JobKind.REFINE_REGION)] == [JobStatus.SUCCEEDED]
    element = next(element for element in _elements(world, document_id) if element.corrections)
    assert element.corrections[0].before == "first\nsecond" and element.text == "first second"


def test_a_review_is_refused_while_the_document_is_processing(world):
    document_id = world.upload(pdf_bytes("text"), name="p.pdf").document_id
    with pytest.raises(IngestionError) as refused:  # no published generation yet
        world.ingestion.control.refine(context(USER), document_id, stages=["b"])
    assert refused.value.error.code == "CONTROL_NOT_ALLOWED"


def test_table_answers_must_be_a_grid_of_the_same_characters():
    from types import SimpleNamespace

    from indexer.contract.review import TextSource, UnresolvedKind

    item = SimpleNamespace(kind=UnresolvedKind.TABLE_STRUCTURE, text_source=TextSource.FILE,
                           detail={"rows": [[{"text": "ab"}, {"text": "c"}]]})
    good = [[{"text": "a", "rowspan": 1, "colspan": 1}], [{"text": "bc", "rowspan": 1, "colspan": 1}]]
    assert refinement._table_html(good, item)
    assert refinement._table_html([[{"text": "a"}], [{"text": "c"}]], item) is None  # a character lost
    assert refinement._table_html([[{"text": "a"}, {"text": "b"}], [{"text": "c"}]], item) is None  # a hole
