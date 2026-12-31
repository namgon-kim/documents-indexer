"""Unresolved items and their review (contract 3.16): a fake model answers the batched questions."""
import json
from types import SimpleNamespace

import pytest
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.model_refs import TaskType
from indexer.contract.review import TextSource, UnresolvedKind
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
        self.settings_hash = "sha256:first"
        w.ingestion.runtime.gateway = self

    def __getattr__(self, name):
        return getattr(self.gateway, name)

    def decide(self, call):
        if call.task_type in (TaskType.IMAGE_REVIEW, TaskType.TEXT_REVIEW):
            model = SimpleNamespace(model_id=f"reviewer-{call.task_type.value}", settings_hash=self.settings_hash)
            return SimpleNamespace(task_type=call.task_type, model=model)
        return self.gateway.decide(call)

    def run(self, decision, call, operation):
        if decision.task_type not in (TaskType.IMAGE_REVIEW, TaskType.TEXT_REVIEW):
            return self.gateway.run(decision, call, operation)
        outer = self

        class Adapter:
            def complete(self, payload, *, timeout):
                content = payload["messages"][-1]["content"]
                text = content[0]["text"] if isinstance(content, list) else content
                items = json.loads(text)["items"]
                outer.asked.append((decision.task_type, [item["kind"] for item in items]))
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
    item = SimpleNamespace(kind=UnresolvedKind.TABLE_STRUCTURE, text_source=TextSource.FILE,
                           detail={"rows": [[{"text": "ab"}, {"text": "c"}]]})
    good = [[{"text": "ab", "rowspan": 1, "colspan": 1}], [{"text": "c", "rowspan": 1, "colspan": 1}]]
    assert refinement._table_html(good, item)
    assert refinement._table_html([[{"text": "a"}], [{"text": "bc"}]], item) is None  # a word cut and rejoined
    assert refinement._table_html([[{"text": "a"}], [{"text": "c"}]], item) is None  # a character lost
    assert refinement._table_html([[{"text": "a"}, {"text": "b"}], [{"text": "c"}]], item) is None  # a hole


@pytest.mark.parametrize("rows, kept", [
    ([["12", "c d"]], True),
    ([["12 c d"]], True),  # merged
    ([["12", "c", "d"]], True),  # split between words
    ([["21", "c d"]], False),  # the number's digits reordered
    ([["1", "2c d"]], False),  # a number cut, its part joined to a word
    ([["12c d"]], False),  # two words joined
    ([["c d", "12"]], False),  # values exchanged
])
def test_a_corrected_table_keeps_each_word_and_number_of_the_file(rows, kept):
    item = SimpleNamespace(kind=UnresolvedKind.TABLE_STRUCTURE, text_source=TextSource.FILE,
                           detail={"rows": [[{"text": "12"}, {"text": "c d"}]]})
    answered = [[{"text": text} for text in row] for row in rows]
    assert (refinement._table_html(answered, item) is not None) is kept


def test_wrapped_lines_of_two_columns_may_be_merged():
    cell = lambda text, **span: {"text": text, **span}
    item = SimpleNamespace(kind=UnresolvedKind.TABLE_STRUCTURE, text_source=TextSource.FILE,
                           detail={"rows": [[cell("a1"), cell("b1")], [cell("a2"), cell("b2")]]})
    assert refinement._table_html([[cell("a1 a2"), cell("b1 b2")]], item)
    assert refinement._table_html([[cell("a1 b2"), cell("b1 a2")]], item) is None


@pytest.mark.parametrize("text, value, verdict", [
    ("the sen-\ntence of 12", "the sentence of 12", "corrected"),
    ("pages 10-\n20", "pages 1020", "undetermined"),
    ("pages 10-\n20", "pages 10-20", "corrected"),
    ("the COVID-\n19 wave", "the COVID-19 wave", "corrected"),  # a hyphen of the word itself stays
    ("a well-\nknown sen-\ntence", "a well-known sentence", "corrected"),  # each line end on its own
    ("the COVID-\n19 wave", "the COVID 19 wave-", "undetermined"),
    ("a well-known sen-\ntence", "a wellknown sentence", "undetermined"),  # not at a line end
    ("rows 12 34", "rows 1234", "undetermined"),
])
def test_a_line_break_repair_keeps_the_numbers(text, value, verdict):
    item = SimpleNamespace(kind=UnresolvedKind.LINE_BREAK, text=text, item_id="i")
    assert refinement.checked(item, "corrected", value).verdict == verdict


@pytest.mark.parametrize("failed", [set(), {1, 2}])
def test_no_quality_stage_for_a_document_read_by_the_whole_document_parser(world, failed):
    reviewer = Reviewer(world, _join_lines)
    world.whole_by_default = True
    world.ingestion.runtime.gateway.gateway.failed = failed  # its text layer is what is left of a failed page
    document_id = _published(world, "first\nsecond", "third")
    record = world.ingestion.control.review_record(document_id)[1]
    assert not [item for item in record.items if item.stage == "b"]
    state = world.ingestion.control.refinement(context(USER), document_id)
    assert next(stage for stage in state["stages"] if stage["stage"] == "b")["state"] == "not_applicable"
    _run_b(world, document_id)
    assert not reviewer.asked


def _suggester(world, *, offset=0):
    """A model that reads "recieve" as a misspelling."""
    gateway, asked = world.ingestion.runtime.gateway, []

    class Suggester(Reviewer):
        def run(self, decision, call, operation):
            if decision.task_type != TaskType.TEXT_REVIEW:
                return super().run(decision, call, operation)

            class Adapter:
                def complete(self, payload, *, timeout):
                    texts = json.loads(payload["messages"][-1]["content"])["texts"]
                    asked.append(texts)
                    found = [{"element_id": item["element_id"], "start": item["text"].index("recieve") + offset,
                              "end": item["text"].index("recieve") + offset + 7, "before": "recieve",
                              "after": "receive"} for item in texts if "recieve" in item["text"]]
                    return {"choices": [{"message": {"content": json.dumps({"suggestions": found})}}]}

            class Result:
                value = operation(Adapter())

            return Result()

    suggester = Suggester(world, lambda item: {"verdict": "undetermined"})
    assert suggester.gateway is gateway
    return asked


def _suggestions(w, document_id):
    return w.ingestion.control.suggestions(context(USER), document_id)[1]


def _correct(w, document_id):
    w.ingestion.control.refine(context(USER), document_id, stages=["a"])
    w.run()


def test_a_suggestion_is_applied_only_when_the_person_accepts_it(world):
    asked = _suggester(world)
    document_id = _published(world, "please recieve this")
    _correct(world, document_id)
    [suggestion] = _suggestions(world, document_id)
    assert suggestion.state == "open" and _elements(world, document_id)[0].text == "please recieve this"
    world.ingestion.control.decide_suggestions(context(USER), document_id, accept=[suggestion.suggestion_id],
                                               reject=[])
    world.run()
    [element] = _elements(world, document_id)
    assert element.text == "please receive this" and element.corrections[0].before == "recieve"
    assert element.corrections[0].origin == "user" and len(asked) == 1
    with pytest.raises(IngestionError) as again:
        world.ingestion.control.decide_suggestions(context(USER), document_id, accept=[suggestion.suggestion_id],
                                                   reject=[])
    assert again.value.error.code == "INVALID_REQUEST"
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.run()
    assert _elements(world, document_id)[0].text == "please receive this"  # the choice survives the re-read


def test_a_suggestion_whose_range_does_not_hold_its_words_is_dropped(world):
    _suggester(world, offset=1)
    document_id = _published(world, "please recieve this")
    _correct(world, document_id)
    assert _suggestions(world, document_id) == []


def test_the_review_endpoints(world, tmp_path):
    from indexer.config import Config

    from apps.api.main import create_app
    from tests.support.api import Api, error_of, signed_in
    from tests.support.ingestion import OTHER

    _suggester(world)
    app = create_app(Config(tmp_path / "data", access_key="k" * 32, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)
    client, csrf = signed_in(app)
    api = Api(client, csrf)
    try:
        uploaded = api.upload(pdf_bytes("please recieve this"), name="p.pdf", page_ocr='{"whole_document": false}',
                              refinement='{"a": true, "b": false}')
        document_id = uploaded.json()["document_id"]
        world.run()
        path = f"/v1/documents/{document_id}"
        assert api.get(f"{path}/refinement").json()["selection"] == {"a": True, "b": False}
        answered = api.get(f"{path}/typo-suggestions")
        assert answered.status_code == 200, answered.text
        [unit] = answered.json()["units"]
        [found] = unit["suggestions"]
        assert unit["ordinal"] == 1 and found["before"] == "recieve" and "recieve" in found["text"]
        error_of(api.get(f"{path}/typo-suggestions", OTHER), 404, "DOCUMENT_NOT_FOUND")
        chosen = api.send("POST", f"{path}/typo-suggestions/decisions", reject=[found["suggestion_id"]])
        assert chosen.status_code == 202, chosen.text
        assert api.get(f"{path}/typo-suggestions").json()["units"] == []
        started = api.send("POST", f"{path}/refinement", stages=["b"])
        assert started.status_code == 202, started.text
    finally:
        client.__exit__(None, None, None)


# --- defects found by review ------------------------------------------------------------------------------------

def test_the_worker_takes_every_kind_of_job_by_default():
    from indexer.ingestion import cli
    from indexer.ingestion.scheduler.runner import HANDLERS

    assert set(cli.DEFAULT_QUEUES.split(",")) == {kind.value for kind in HANDLERS}


def _denied(actor=USER):
    from indexer.contract.common import DataPolicy

    base = context(actor)
    return base.model_copy(update={"data_policy": DataPolicy(external_transfer="denied",
                                                             policy_version=base.data_policy.policy_version)})


def test_a_review_that_replaces_waiting_work_keeps_its_denial_and_declarations(world):
    Reviewer(world, _join_lines)
    document_id = _published(world, "first\nsecond")
    world.ingestion.control.reprocess(_denied(), document_id, reason="user_request", page_ocr={"ocr": "auto"})
    worker = world.ingestion.worker(owner="w")
    while not [job for job in _jobs(world, document_id, JobKind.PUBLISH) if job.status == JobStatus.QUEUED]:
        worker.run_once()
    world.ingestion.control.refine(context(USER), document_id, stages=["b"])
    [review] = [job for job in _jobs(world, document_id, JobKind.REFINE_REGION) if job.status == JobStatus.QUEUED]
    assert review.payload["data_policy"]["external_transfer"] == "denied"
    assert "page_ocr" in review.payload


def test_a_review_merged_into_a_waiting_extraction_keeps_its_denial(world):
    document_id = _published(world, "first")
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.ingestion.control.refine(_denied(), document_id, stages=["b"])
    [extract] = [job for job in _jobs(world, document_id, JobKind.EXTRACT) if job.status == JobStatus.QUEUED]
    assert extract.payload["data_policy"]["external_transfer"] == "denied"


def test_a_rejection_survives_a_reprocess_that_waits_to_be_published(world):
    _suggester(world)
    document_id = _published(world, "please recieve this")
    _correct(world, document_id)
    [suggestion] = _suggestions(world, document_id)
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    worker = world.ingestion.worker(owner="w")
    while not [job for job in _jobs(world, document_id, JobKind.REFINE_REGION) if job.status == JobStatus.QUEUED]:
        worker.run_once()
    world.ingestion.control.decide_suggestions(context(USER), document_id, accept=[],
                                               reject=[suggestion.suggestion_id])
    world.run()
    assert _suggestions(world, document_id) == []


def test_suggestions_left_after_one_is_applied_point_at_their_words(world):
    _suggester_of(world, {"teh": "the", "recieve": "i did receive"})
    document_id = _published(world, "recieve teh end")
    _correct(world, document_id)
    first = next(item for item in _suggestions(world, document_id) if item.before == "recieve")
    world.ingestion.control.decide_suggestions(context(USER), document_id, accept=[first.suggestion_id], reject=[])
    world.run()
    [left] = _suggestions(world, document_id)
    text = _elements(world, document_id)[0].text
    assert text[left.range.start:left.range.end] == "teh"


def _suggester_of(world, words):
    class Suggester(Reviewer):
        def run(self, decision, call, operation):
            if decision.task_type != TaskType.TEXT_REVIEW:
                return super().run(decision, call, operation)

            class Adapter:
                def complete(_, payload, *, timeout):
                    texts = json.loads(payload["messages"][-1]["content"])["texts"]
                    self.calls.append(texts)
                    found = [{"element_id": item["element_id"], "start": item["text"].index(before),
                              "end": item["text"].index(before) + len(before), "before": before, "after": after}
                             for item in texts for before, after in words.items() if before in item["text"]]
                    return {"choices": [{"message": {"content": json.dumps({"suggestions": found})}}]}

            class Result:
                value = operation(Adapter())

            return Result()

    suggester = Suggester(world, lambda item: {"verdict": "undetermined"})
    suggester.calls = []
    return suggester


def test_suggestion_calls_already_made_are_not_made_again(world):
    suggester = _suggester_of(world, {"recieve": "receive"})
    document_id = _published(world, "please recieve this")
    failed = []
    world.ingestion.control.refine(context(USER), document_id, stages=["a"])
    from indexer.ingestion.workers import refine

    keep = refine._keep

    def interrupted(*args):
        if not failed:
            failed.append(True)
            raise RuntimeError("interrupted after the calls")
        return keep(*args)

    refine._keep = interrupted
    try:
        world.run()
        world.clock.advance(minutes=10)
        world.run()
    finally:
        refine._keep = keep
    assert failed and len(suggester.calls) == 1
    assert [item.before for item in _suggestions(world, document_id)] == ["recieve"]


@pytest.mark.parametrize("rows", [[[]], [[], []]])
def test_a_table_answer_without_a_cell_is_not_applied(rows):
    from types import SimpleNamespace

    from indexer.contract.review import TextSource, UnresolvedKind

    item = SimpleNamespace(kind=UnresolvedKind.TABLE_STRUCTURE, text_source=TextSource.FILE,
                           detail={"rows": [[{"text": "a"}]]})
    assert refinement._table_html(rows, item) is None


def test_an_answer_that_cannot_be_checked_fails_only_its_item(world, monkeypatch):
    checked = refinement.checked

    def breaking(item, verdict, value):
        if item.kind.value == "page_boundary":
            raise TypeError("an answer of an unexpected shape")
        return checked(item, verdict, value)

    monkeypatch.setattr(refinement, "checked", breaking)
    Reviewer(world, _join_lines)
    document_id = _published(world, "first\nsecond", "third")
    _run_b(world, document_id)
    assert [job.status for job in _jobs(world, document_id, JobKind.REFINE_REGION)] == [JobStatus.SUCCEEDED]
    assert any(element.text == "first second" for element in _elements(world, document_id))


@pytest.mark.parametrize("task, model_type, capability", [
    (TaskType.TEXT_REVIEW, "llm", ["text_generation", "structured_output"]),
    (TaskType.IMAGE_REVIEW, "vlm", ["image_input"])])
def test_a_registered_default_model_is_called_over_its_adapter(tmp_path, task, model_type, capability):
    """No stand-in gateway: registry, decision and adapter are the real ones, the provider is a mock transport."""
    from indexer.model_gateway import ModelCall

    from tests.support.models import ALLOWED, make_world, model, provider, put_task_default

    models = make_world(tmp_path)
    models.service.put_provider(provider(), credential=None)
    models.service.put_model(model("reviewer", model_type=model_type, capabilities=capability))
    put_task_default(models.service, task, "reviewer", [], context(USER).actor, None)
    models.http.responses["/chat/completions"] = [(200, {"choices": [{"message": {"content": "{}"}}]})]
    gateway = models.gateway()
    call = ModelCall(task, ALLOWED, (), phase="processing")
    gateway.run(gateway.decide(call), call, lambda adapter: adapter.complete({"messages": []}, timeout=1.0))
    assert [request.url.path for request in models.http.requests][-1].endswith("/chat/completions")


# --- an answer is reused only for the same input, model and prompt (3.16) ------------------------------------------

def _boundary(w, verdict):
    """A two-page document whose page boundary `verdict["now"]` answers; `verdict["now"]` None fails the call."""
    def answer(item):
        if verdict["now"] is None:
            raise RuntimeError("the model cannot be reached")
        return verdict["now"] if item["kind"] == "page_boundary" else {"verdict": "undetermined"}

    reviewer = Reviewer(w, answer)
    return reviewer, _published(w, "the sales are", "one hundred billion")


def _links(w, document_id):
    generation = w.stores.publication.generation_state(document_id).active_generation
    return generation, [item.relation_type for item in w.stores.models.list_relations(document_id, generation)
                        if item.relation_type == "continues"]


def test_the_same_model_and_prompt_are_not_asked_again_even_when_undetermined(world):
    verdict = {"now": {"verdict": "undetermined"}}
    reviewer, document_id = _boundary(world, verdict)
    _run_b(world, document_id)
    calls = len(reviewer.asked)
    verdict["now"] = {"verdict": "continues", "value": "space"}
    _run_b(world, document_id)
    assert len(reviewer.asked) == calls and _links(world, document_id)[1] == []


@pytest.mark.parametrize("change", ["model", "prompt"])
def test_another_model_or_prompt_is_asked_and_its_answer_can_take_a_correction_out(world, monkeypatch, change):
    from indexer.ingestion.workers import refine

    verdict = {"now": {"verdict": "continues", "value": "space"}}
    reviewer, document_id = _boundary(world, verdict)
    _run_b(world, document_id)
    before, links = _links(world, document_id)
    calls = len(reviewer.asked)
    assert links
    if change == "model":
        reviewer.settings_hash = "sha256:second"
    else:
        monkeypatch.setattr(refine, "PROMPT_VERSION", "review-next")
    verdict["now"] = {"verdict": "undetermined"}
    _run_b(world, document_id)
    after, links = _links(world, document_id)
    assert len(reviewer.asked) == calls + 1 and after != before and links == []


def test_an_answer_stays_when_asking_another_model_fails(world):
    verdict = {"now": {"verdict": "continues", "value": "space"}}
    reviewer, document_id = _boundary(world, verdict)
    _run_b(world, document_id)
    held = _links(world, document_id)
    calls = len(reviewer.asked)
    reviewer.settings_hash, verdict["now"] = "sha256:second", None
    _run_b(world, document_id)
    assert _links(world, document_id) == held
    verdict["now"] = {"verdict": "separate"}
    _run_b(world, document_id)  # the failed model has given no answer: it is asked again
    assert _links(world, document_id)[1] == [] and len(reviewer.asked) == calls + 2  # the failed one and this


def test_an_answer_about_another_picture_is_dropped():
    from types import SimpleNamespace

    from indexer.ingestion.workers import refine

    asked = {"model_id": "m", "settings_hash": "s", "prompt": "p", "image": "one"}
    item = SimpleNamespace(item_id="i")
    reviewer = SimpleNamespace(answers={"i": SimpleNamespace(asked=asked)}, known=lambda item: True)
    assert not refine._Reviewer.needs(reviewer, item, dict(asked))
    assert refine._Reviewer.needs(reviewer, item, {**asked, "settings_hash": "t"}) and reviewer.answers
    assert refine._Reviewer.needs(reviewer, item, {**asked, "image": "two"}) and not reviewer.answers


def test_suggestions_are_asked_again_of_another_model(world):
    suggester = _suggester_of(world, {"recieve": "receive"})
    document_id = _published(world, "please recieve this")
    _correct(world, document_id)
    _correct(world, document_id)
    assert len(suggester.calls) == 1
    suggester.settings_hash = "sha256:second"
    _correct(world, document_id)
    assert len(suggester.calls) == 2 and len(_suggestions(world, document_id)) == 1
