"""The assessor over the model gateway (contract 3.13; #61 review N01, N05, N08–N11): targets and calls, the one
check of model outputs, per-target completion and failure, and the right to assess."""
import json
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from indexer.contract.common import DataPolicy
from indexer.contract.ingestion import SecurityAssessmentCriteria
from indexer.contract.values import SourceLocation, SourceRange
from indexer.model_registry.errors import model_error
from indexer.security import (
    AssessmentDeferred,
    AssessmentRequest,
    BaseInstructions,
    assessment_value,
    make_item,
)
from indexer.security.gateway_assessor import GatewayAssessor
from indexer.security.service import OutputInvalid, parse_output

from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_security_service import register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


def para(number: int, text: str):
    """A body text item of paragraph `number`."""
    location = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="page", page_number=1,
                              paragraph_path=[number])
    source_range = SourceRange(document_id="d1", source_unit_ids=["u1"], source_locations=[location])
    return make_item(source_range, "body_text", assessment_value("body_text", text=text))


def unit(number: int, *parts: str):
    """A content unit of several paragraphs or table rows."""
    location = SourceLocation(document_id="d1", source_unit_id=f"u{number}", unit_kind="page", page_number=number)
    source_range = SourceRange(document_id="d1", source_unit_ids=[f"u{number}"], source_locations=[location])
    return make_item(source_range, "body_text", assessment_value("body_text", text="\n".join(parts)), parts=parts)


def request(*items, holds=None, defer_transient=False):
    return AssessmentRequest(document_id="d1", trigger="upload", items=items,
                             document_policy={"external_transfer": "allowed", "policy_version": "p1"},
                             request_policy=None, base_instructions=BaseInstructions("b", "base"),
                             additional_instructions=None,
                             criteria=SecurityAssessmentCriteria(base_version="b", additional_instructions_version=None),
                             holds=holds, defer_transient=defer_transient)


def _refusal(status, text):
    sent = httpx.Request("POST", "http://model/chat/completions")
    return httpx.HTTPStatusError(text, request=sent, response=httpx.Response(status, request=sent, text=text))


class Model:
    """A model gateway judging each numbered item on its own content (`sensitive(content)`): it refuses a call of
    more than `limit` content bytes as too long, fails a call when `fails(contents)`, and runs `during(contents)`
    inside each call."""

    def __init__(self, *, limit=None, context_tokens=None, sensitive=lambda content: "기밀" in content,
                 fails=lambda contents: False, during=lambda contents: None):
        self.settings = {"context_tokens": context_tokens, "max_output_tokens": 10} if context_tokens else {}
        self.limit, self.sensitive, self.fails, self.during = limit, sensitive, fails, during
        self.calls = []

    def decide(self, call):
        return SimpleNamespace(model=SimpleNamespace(settings=self.settings))

    def request_only_restriction(self, call):
        return False

    def run(self, decision, call, operation):
        return operation(self)

    def complete(self, payload, timeout):
        contents = [item["content"] for item in json.loads(payload["messages"][1]["content"])["items"]]
        self.calls.append(contents)
        self.during(contents)
        if self.fails(contents):
            error = RuntimeError("provider unavailable")
            error.error = _transient()
            raise error
        if self.limit is not None and sum(len(content.encode()) for content in contents) > self.limit:
            raise model_error("INVALID_REQUEST", "too long", reason="input_too_long")
        marked = [bool(self.sensitive(content)) for content in contents]
        output = {"classification": "sensitive" if any(marked) else "general", "confidence": 0.9,
                  "items": [{"index": index, "classification": "sensitive" if flag else "general", "confidence": 0.9}
                            for index, flag in enumerate(marked)],
                  "findings": [{"category": "c", "reason": "r", "item_indexes": [index], "classification": "sensitive"}
                               for index, flag in enumerate(marked) if flag]}
        return _completion(output)


def _completion(output):
    return SimpleNamespace(value={"choices": [{"message": {"content": json.dumps(output)}}]}, usage=None)


def _transient():
    from indexer.contract.errors import make_error

    return make_error("DEPENDENCY_UNAVAILABLE", "down")


def _outcome(reply, count):
    """Each request item's result: its classification, or its failure's code."""
    results = {item["index"]: item["classification"] for item in (reply.output or {}).get("items", ())}
    if reply.status == "failed":
        return [reply.error.code] * count
    return [results.get(index) or reply.failures[index].code for index in range(count)]


def _lengths(model):
    return [[len(content) for content in call] for call in model.calls]


# --- targets and calls --------------------------------------------------------------------------------------------

def test_a_combination_is_judged_within_one_target_and_never_across_targets():
    both = lambda content: "속성A" in content and "속성B" in content
    model = Model(sensitive=both)
    assert _outcome(GatewayAssessor(model)(request(para(1, "속성A, 속성B"))), 1) == ["sensitive"]
    model = Model(sensitive=both)
    reply = GatewayAssessor(model)(request(para(1, "속성A"), para(2, "속성B")))
    assert _outcome(reply, 2) == ["general", "general"] and model.calls == [["속성A", "속성B"]]


def test_a_request_larger_than_the_model_input_is_packed_into_calls_of_whole_targets():
    texts = [" ".join(f"문단{index}-{word}" for word in range(40)) for index in range(40)]
    texts[30] += " 기밀"
    model = Model(context_tokens=6000)
    reply = GatewayAssessor(model)(request(*[para(index + 1, text) for index, text in enumerate(texts)]))
    assert len(model.calls) > 1 and all(len("".join(call).encode()) < 6000 for call in model.calls)
    assert [content for call in model.calls for content in call] == texts  # each whole, once, in order
    assert _outcome(reply, 40) == ["general"] * 30 + ["sensitive"] + ["general"] * 9
    assert [finding["item_indexes"] for finding in reply.output["findings"]] == [[30]]


def test_the_estimate_packs_targets_apart_but_never_splits_one():
    model = Model(context_tokens=1000)
    reply = GatewayAssessor(model)(request(para(1, "설명"), para(2, "x" * 5000)))
    assert _outcome(reply, 2) == ["general", "general"] and _lengths(model) == [[2], [5000]]


def test_a_refused_call_is_repacked_and_never_fails_what_fits():
    model = Model(limit=1000)
    reply = GatewayAssessor(model)(request(para(1, "a" * 900), para(2, "b" * 300)))
    assert _outcome(reply, 2) == ["general", "general"] and _lengths(model) == [[900, 300], [900], [300]]


def test_one_refusal_never_shrinks_the_other_calls():
    model = Model(limit=1000)
    items = [para(1, "a" * 600), para(2, "b" * 600), para(3, "c" * 300), para(4, "d" * 300)]
    assert _outcome(GatewayAssessor(model)(request(*items)), 4) == ["general"] * 4
    assert _lengths(model) == [[600, 600, 300, 300], [600, 600], [600], [600], [300, 300]]


def test_a_target_is_too_large_only_when_refused_alone_and_never_fails_another():
    model = Model(limit=1000, context_tokens=3000)
    reply = GatewayAssessor(model)(request(para(1, "짧은 문단"), para(2, "x" * 5000)))
    assert _outcome(reply, 2) == ["general", "SECURITY_INPUT_TOO_LARGE"]
    assert not reply.failures[1].retryable and ["짧은 문단"] in model.calls


# --- the one check of model outputs -------------------------------------------------------------------------------

def test_every_call_is_checked_like_a_single_reply():
    """An output outside the format fails the targets of its own call only."""
    def assessed(*outputs):
        replies = list(outputs)

        class Scripted(Model):
            def complete(self, payload, timeout):
                return _completion(replies.pop(0))

        return GatewayAssessor(Scripted(context_tokens=1))(request(para(1, "가"), para(2, "나")))

    valid = {"classification": "general", "confidence": 0.8, "findings": []}
    invalid = assessed({"classification": "general", "confidence": "invalid", "findings": []}, valid)
    assert _outcome(invalid, 2) == ["SECURITY_OUTPUT_INVALID", "general"]
    outside = assessed({"classification": "general", "confidence": 0.9, "findings": [
        {"category": "c", "reason": "r", "item_indexes": [1]}]}, valid)  # a finding outside its call
    assert _outcome(outside, 2) == ["SECURITY_OUTPUT_INVALID", "general"]


@pytest.mark.parametrize("raw, count", [
    # a finding names one item
    ({"classification": "sensitive",
      "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "sensitive"}],
      "findings": [{"category": "c", "reason": "r", "item_indexes": [0, 1], "classification": "sensitive"}]}, 2),
    # an item is at least as restrictive as a finding on it
    ({"classification": "general", "findings": [
        {"category": "c", "reason": "r", "item_indexes": [0], "classification": "sensitive"}]}, 1),
    # the whole is the most restrictive of the items
    ({"classification": "sensitive", "findings": [],
      "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "general"}]}, 2),
    # a request of several items has each item's result
    ({"classification": "general", "findings": []}, 2),
])
def test_an_output_that_does_not_explain_its_classification_is_no_result(raw, count):
    with pytest.raises(OutputInvalid):
        parse_output(raw, count)


# --- the right to assess ------------------------------------------------------------------------------------------

def test_a_target_whose_right_is_lost_is_not_sent():
    held = [[0, 1], []]
    model = Model(context_tokens=1)
    reply = GatewayAssessor(model)(request(para(1, "첫"), para(2, "둘"), holds=lambda: held.pop(0)))
    # the second is never sent, and the first's result, which could not be recorded, is not given either
    assert model.calls == [["첫"]] and _outcome(reply, 2) == ["STALE_WORKER", "STALE_WORKER"]


def _judge(stores, model, *texts, **options):
    from indexer.contract.values import Completeness

    register(stores)
    return service(stores, GatewayAssessor(model)).assess_document(
        "d1", [para(index, text) for index, text in enumerate(texts, 1)], trigger="upload", requested_by=USER,
        generation=1, coverage=lambda judged: Completeness(state="complete", reasons=[]), **options)


def _take_over(stores):
    from datetime import timedelta

    from indexer.store.security.interface import document_lease_key

    sha = stores.documents.get_document("d1").document.file.sha256
    assert stores.security.assessment_leases.acquire(("d1", document_lease_key(sha)), "other", timedelta(minutes=5))


def test_a_judgment_longer_than_the_lease_is_recorded_while_its_right_is_renewed(stores):
    model = Model(context_tokens=1, during=lambda contents: stores.clock.advance(minutes=3))
    outcome = _judge(stores, model, "하나", "둘", "셋")
    assert len(model.calls) == 3 and outcome.status == "assessed"
    assert [record.execution_status for record in stores.security.list_assessments("d1")] == ["succeeded"]


def test_no_provider_request_is_made_after_the_right_is_lost(stores):
    """The wait for a provider slot outlives the lease and another caller takes the document version."""
    class SlowSlot(Model):
        def run(self, decision, call, operation):
            stores.clock.advance(minutes=6)
            _take_over(stores)
            return operation(self)

    model = SlowSlot()
    outcome = _judge(stores, model, "본문")
    assert model.calls == [] and outcome.status == "unavailable" and stores.security.list_assessments("d1") == []


def test_every_retry_of_a_provider_request_renews_the_right(stores):
    """Four minutes pass before each of two attempts (eight in all, past the five-minute lease)."""
    class Retrying(Model):
        def run(self, decision, call, operation):
            for attempt in range(2):
                stores.clock.advance(minutes=4)
                try:
                    return operation(self)
                except httpx.HTTPStatusError:
                    if attempt:
                        raise

        def complete(self, payload, timeout):
            if not self.calls:
                self.calls.append("throttled")
                raise _refusal(429, "busy")
            return super().complete(payload, timeout)

    assert _judge(stores, Retrying(), "본문").status == "assessed"
    assert [record.execution_status for record in stores.security.list_assessments("d1")] == ["succeeded"]


def test_a_transient_failure_of_an_attempt_the_job_retries_is_not_recorded(stores):
    model = Model(context_tokens=1, fails=lambda contents: contents == ["둘"])
    with pytest.raises(AssessmentDeferred) as raised:
        _judge(stores, model, "하나", "둘", defer_transient=True)
    assert raised.value.error.retryable and stores.security.list_assessments("d1") == []


def test_the_model_is_chosen_under_the_request_policy_when_the_request_carries_one():
    from dataclasses import replace

    chosen = []

    class Recording(Model):
        def decide(self, call):
            chosen.append(call.data_policy.external_transfer)
            return super().decide(call)

    allowed = DataPolicy(external_transfer="allowed", policy_version="p1")
    denied = DataPolicy(external_transfer="denied", policy_version="p2")
    asked = replace(request(para(1, "본문")), document_policy=allowed)
    GatewayAssessor(Recording())(asked)
    GatewayAssessor(Recording())(replace(asked, request_policy=denied))
    assert chosen == ["allowed", "denied"]


# --- a unit that does not fit in one call (3.13 `document` 방식, 호출) ----------------------------------------------

LONG, SECRET = "a" * 600, "기밀 " * 80


def test_a_unit_refused_alone_is_judged_by_its_parts_and_is_sensitive_when_one_is():
    model = Model(limit=1000)
    reply = GatewayAssessor(model)(request(unit(1, LONG, SECRET), para(2, "짧은 문단")))
    assert _outcome(reply, 2) == ["sensitive", "general"] and reply.partial == frozenset()
    assert [LONG] in model.calls and [SECRET] in model.calls
    assert [finding["item_indexes"] for finding in reply.output["findings"]] == [[0]]


def test_a_split_unit_with_no_sensitive_part_fails_because_its_parts_were_not_judged_together():
    model = Model(limit=1000)
    reply = GatewayAssessor(model)(request(unit(1, LONG, "b" * 600), para(2, "짧은 문단")))
    assert _outcome(reply, 2) == ["SECURITY_INPUT_TOO_LARGE", "general"] and ["b" * 600] in model.calls


def test_a_split_unit_with_a_part_without_a_result_is_sensitive_but_not_wholly_judged():
    reply = GatewayAssessor(Model(limit=1000))(request(unit(1, "x" * 5000, "기밀 문단")))
    assert _outcome(reply, 1) == ["sensitive"] and reply.partial == {0}


def test_a_split_unit_leaves_a_transient_failure_of_a_part_retryable():
    """The part not judged could be the sensitive one: the job's retry judges the unit again."""
    model = Model(limit=1000, context_tokens=1, fails=lambda contents: contents == ["b" * 600])
    reply = GatewayAssessor(model)(request(unit(1, LONG, "b" * 600)))
    assert reply.status == "failed" and reply.error.retryable


def test_a_unit_without_smaller_units_is_not_sent_again():
    model = Model(limit=1000)
    assert _outcome(GatewayAssessor(model)(request(unit(1, "x" * 5000))), 1) == ["SECURITY_INPUT_TOO_LARGE"]
    assert len(model.calls) == 1


def test_the_record_of_a_split_sensitive_unit_names_only_wholly_judged_units(stores):
    from indexer.contract.values import Completeness

    register(stores)
    judged = []

    def coverage(done):
        judged.append(done)
        return Completeness(state="complete", reasons=[])

    items = [unit(1, "x" * 5000, "기밀 문단"), unit(2, "둘째 본문")]
    outcome = service(stores, GatewayAssessor(Model(limit=1000))).assess_document(
        "d1", items, trigger="upload", requested_by=USER, generation=1, coverage=coverage)
    record = stores.security.get_assessment(outcome.assessment_id)
    assert (record.execution_status, record.classification) == ("succeeded", "sensitive")
    assert judged == [[1]] and [item.content_hash for item in record.target.items] == [items[1].content_hash]


# --- what a reply leaves unknown, and what is the caller's ---------------------------------------------------------

def test_items_without_readable_content_make_no_model_call():
    model = Model()
    reply = GatewayAssessor(model)(request(para(1, "  "), para(2, "")))
    assert (reply.status, reply.error.code, model.calls) == ("failed", "SECURITY_CONTENT_UNAVAILABLE", [])


class Undecidable(Model):
    """No model can be decided: `error` is the gateway's decision error."""

    def __init__(self, error, *, request_only=False):
        super().__init__()
        self.error, self.request_only = error, request_only

    def decide(self, call):
        error = RuntimeError("no decision")
        error.error = self.error
        raise error

    def request_only_restriction(self, call):
        return self.request_only


def test_a_retryable_model_selection_error_is_left_to_the_job_retry():
    with pytest.raises(RuntimeError) as raised:
        GatewayAssessor(Undecidable(_transient()))(request(para(1, "본문"), defer_transient=True))
    assert raised.value.error.retryable
    assert GatewayAssessor(Undecidable(_transient()))(request(para(1, "본문"))).status == "no_model"


@pytest.mark.parametrize("request_only", [True, False])
def test_the_request_only_restriction_of_a_missing_model_is_passed_on(request_only):
    reply = GatewayAssessor(Undecidable(_transient(), request_only=request_only))(request(para(1, "본문")))
    assert (reply.status, reply.request_only) == ("no_model", request_only)


def test_a_confidence_the_model_does_not_give_stays_unknown():
    class Unsure(Model):
        def complete(self, payload, timeout):
            return _completion({"classification": "general", "findings": [], "items": [
                {"index": 0, "classification": "general", "confidence": None},
                {"index": 1, "classification": "general", "confidence": 0.9}]})

    reply = GatewayAssessor(Unsure())(request(para(1, "가"), para(2, "나")))
    assert reply.output["confidence"] is None


def test_a_store_error_while_renewing_the_right_is_the_callers(stores, monkeypatch):
    from indexer.store.errors import StoreError, store_error

    leases = stores.security.assessment_leases
    renew, failures = leases.renew, [store_error("DEPENDENCY_UNAVAILABLE", "store down")]

    def once(*args):
        if failures:
            raise failures.pop()
        return renew(*args)

    monkeypatch.setattr(leases, "renew", once)
    model = Model()
    with pytest.raises(StoreError) as raised:
        _judge(stores, model, "본문")
    assert raised.value.code == "DEPENDENCY_UNAVAILABLE"
    assert model.calls == [] and stores.security.list_assessments("d1") == []


def test_a_split_unit_fails_with_the_cause_that_left_a_part_unjudged():
    class Garbled(Model):
        def complete(self, payload, timeout):
            done = super().complete(payload, timeout)
            return _completion({"nonsense": True}) if self.calls[-1] == ["b" * 600] else done

    reply = GatewayAssessor(Garbled(limit=1000, context_tokens=1))(request(unit(1, LONG, "b" * 600)))
    assert _outcome(reply, 1) == ["SECURITY_OUTPUT_INVALID"]


@pytest.mark.parametrize("stage", ["decide", "call"])
@pytest.mark.parametrize(("failure", "code"), [(psycopg.OperationalError("lost"), "DEPENDENCY_UNAVAILABLE"),
                                              (KeyError("a bug"), "INTERNAL_ERROR")])
def test_1_8_an_assessment_that_fails_outside_the_gateway_is_classified_by_what_failed(stage, failure, code):
    class Failing(Model):
        def decide(self, call):
            if stage == "decide":
                raise failure
            return super().decide(call)

        def complete(self, payload, timeout):
            raise failure

    reply = GatewayAssessor(Failing())(request(para(1, "본문")))
    assert reply.status == ("no_model" if stage == "decide" else "failed") and reply.error.code == code
