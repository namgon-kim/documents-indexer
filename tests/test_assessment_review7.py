"""#61 seventh review (N09-1, N11-1, N12): an estimate of the model input never decides a judgment, the right to
assess lives exactly as long as each provider request, and a pre-provision check applies the document's final state
to every item it returns."""
from datetime import timedelta

from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import para
from tests.test_assessment_review5 import _blocks, _cell, _request
from tests.test_assessment_review6 import Model, _assessor, _outcome
from tests.test_security_service import FakeGateway, context, item, published, register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- N09-1: the estimate only packs targets ------------------------------------------------------------------------

def _wide_block():
    """A 40-row block larger than the planned call of a model registered with 8192 context tokens."""
    cells = [_cell(0, 0, "항목", True), _cell(0, 1, "값", True)]
    cells += [cell for row in range(1, 40) for cell in (_cell(row, 0, f"행{row}", True), _cell(row, 1, "값 " * 30))]
    return _blocks(cells)[0]


def test_n09_1_a_target_the_model_takes_is_judged_whole_whatever_its_context_setting():
    """The reproduction: the same block, a model that takes it whole, two context settings — one call each and the
    same result; the smaller setting no longer splits it into an unconfirmed combination."""
    results = []
    for tokens in (8192, 16000):
        model = Model(context_tokens=tokens)
        results.append(_outcome(_assessor(model)(_request(_wide_block())), 1))
        assert len(model.calls) == 1 and len(model.calls[0]) == 1
    assert results == [["general"], ["general"]]


def test_n09_1_the_estimate_packs_targets_apart_but_never_splits_one():
    """A target beyond the planned call goes whole in a call of its own; the other targets are packed as planned."""
    caption, block = para("u1", 1, "표 설명"), _wide_block()
    model = Model(context_tokens=8192)
    reply = _assessor(model)(_request(caption, block))
    assert _outcome(reply, 2) == ["general", "general"]
    assert [len(call) for call in model.calls] == [1, 1] and model.calls[1][0].count("\n[column header] 0,0") == 39


# --- N11-1: the right is renewed at each provider request -----------------------------------------------------------

def test_n11_1_no_provider_request_is_made_after_the_right_is_lost(stores):
    """The reproduction: the wait for a provider slot outlives the lease and another caller takes the item — the
    request is never made, and nothing is recorded."""
    from indexer.store.security.interface import item_lease_key

    register(stores)
    first = para("u1", 1, "첫 문단")

    class SlowSlot(Model):
        def run(self, decision, call, operation):
            stores.clock.advance(minutes=6)  # waited for a provider slot
            stores.security.assessment_leases.acquire(("d1", item_lease_key(first)), "other-caller",
                                                      timedelta(minutes=5))
            return operation(self)

    model = SlowSlot()
    outcome = service(stores, _assessor(model)).assess("d1", [first], trigger="upload", requested_by=USER)
    assert model.calls == [] and outcome.statuses == ("unavailable",)
    assert stores.security.list_assessments("d1") == []


def test_n11_1_every_retry_of_a_provider_request_renews_the_right(stores):
    """A request the provider throttles and the gateway retries after backoff (four minutes before each attempt,
    eight in all): the right is renewed at each attempt, so the result is recorded."""
    import httpx

    register(stores)

    class Retrying(Model):
        def run(self, decision, call, operation):
            for attempt in range(2):
                stores.clock.advance(minutes=4)  # the slot wait and the backoff before the attempt
                try:
                    return operation(self)
                except httpx.HTTPStatusError:
                    if attempt:
                        raise

        def complete(self, payload, timeout):
            if not self.calls:
                self.calls.append("throttled")
                request = httpx.Request("POST", "http://model/chat/completions")
                raise httpx.HTTPStatusError("busy", request=request, response=httpx.Response(429, request=request))
            return super().complete(payload, timeout)

    outcome = service(stores, _assessor(Retrying())).assess("d1", [para("u1", 1, "본문")], trigger="upload",
                                                            requested_by=USER)
    assert outcome.statuses == ("assessed",)
    assert [record.execution_status for record in stores.security.list_assessments("d1")] == ["succeeded"]


# --- N12: the document's final state applies to every item --------------------------------------------------------

def _check(stores, before=None):
    published(stores)
    assessed, new = item("u1"), item("u2", "새 내용")
    return service(stores, FakeGateway("general", before=before)).ensure_assessed(
        "d1", [assessed, new], "direct_read", context(USER), generation=1)


def test_n12_a_document_made_pending_during_the_check_provides_none_of_its_items(stores):
    """The reproduction: one item found assessed, one assessed now; meanwhile another job makes the document wait
    for approval — neither item is provided."""
    from indexer.contract.ingestion import ApprovalState

    def other_job(request):
        service(stores, FakeGateway("sensitive")).assess("d1", [item("u3", "다른 작업")], trigger="reprocess",
                                                         requested_by=USER)

    check = _check(stores, other_job)
    assert check.state.approval_state == ApprovalState.PENDING
    assert check.statuses == ("unavailable", "unavailable")


def test_n12_a_document_still_provided_provides_both_items(stores):
    assert _check(stores).statuses == ("provisionable", "provisionable")
