"""#61 fourth review (N02-1, N03, N04, R09-4): the meaning of a result kept through merging, every value assessed as
it is provided, each item's lease guarding every record of its results, and no value assessed in part."""
from datetime import timedelta

from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import MarkerGateway, para
from tests.test_security_service import register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- N04 ---------------------------------------------------------------------------------------------------------

def test_n04_records_of_a_call_whose_lease_was_reclaimed_are_rejected(stores):
    """The leases expire and another worker takes an item while the model runs: none of the call's records — one
    per classification of its items, each checked against its items' leases (#61 review N06) — is written."""
    from indexer.store.security.interface import item_lease_key

    register(stores)
    items = [para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")]
    key = ("d1", item_lease_key(items[1]))

    class Reclaimed(MarkerGateway):
        def __call__(self, request):
            stores.clock.advance(minutes=6)
            assert stores.security.assessment_leases.acquire(key, "new-worker", timedelta(minutes=5)) is not None
            return super().__call__(request)

    outcome = service(stores, Reclaimed()).assess("d1", items, trigger="upload", requested_by=USER)
    assert outcome.statuses == ("unavailable", "unavailable")
    assert stores.security.list_assessments("d1") == []


def test_n04_a_live_lease_records_every_classification_of_its_call(stores):
    register(stores)
    items = [para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")]
    service(stores, MarkerGateway()).assess("d1", items, trigger="upload", requested_by=USER)
    assert sorted(record.classification for record in stores.security.list_assessments("d1")) == [
        "general", "sensitive"]


# --- N02-1 -------------------------------------------------------------------------------------------------------

TOGETHER = {"classification": "sensitive", "confidence": 0.9,
            "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "general"}],
            "findings": [{"category": "combination", "reason": "r", "item_indexes": [0, 1],
                          "classification": "sensitive"}]}


def _groups(raw, count):
    from indexer.security.service import parse_output, result_groups

    return [(str(classification), indexes) for classification, indexes in result_groups(parse_output(raw, count),
                                                                                         count)]


def test_n02_1_a_result_means_the_same_whatever_the_calls():
    """Each target's own result is what a single call gives, however the targets went to the model (#61 review N05,
    N10)."""
    from indexer.security.gateway_assessor import GatewayAssessor

    from tests.test_assessment_review import para
    from tests.test_assessment_review5 import UnitModel, _request

    items = (para("u1", 1, "일반"), para("u1", 2, "주민번호"), para("u1", 3, "일반 둘"))
    together, apart = UnitModel(), UnitModel(context_tokens=1)  # one call; one call per target
    one, many = GatewayAssessor(together)(_request(*items)), GatewayAssessor(apart)(_request(*items))
    assert len(together.calls) == 1 and len(apart.calls) == 3
    assert _groups(one.output, 3) == _groups(many.output, 3) == [("general", [0, 2]), ("sensitive", [1])]


def test_n02_1_an_output_that_does_not_explain_its_classification_is_no_result():
    """#61 review N05, N08: a ground names one item and never says more than that item's result; the whole is
    the most restrictive of the items."""
    import pytest
    from indexer.security.service import OutputInvalid, parse_output

    unexplained = {"classification": "sensitive", "findings": [],
                   "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "general"}]}
    unstated = {**TOGETHER, "findings": [{"category": "c", "reason": "r", "item_indexes": [0, 1]}]}
    understated = {**TOGETHER, "classification": "general"}
    for raw in (TOGETHER, unexplained, unstated, understated):
        with pytest.raises(OutputInvalid):
            parse_output(raw, 2)


# --- N03, R09-4 --------------------------------------------------------------------------------------------------

def _block(*cells):
    from indexer.contract.values import SourceLocation
    from indexer.security.elements import TableCell, table_block_items

    [block] = table_block_items(SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="sheet"), "e1",
                                [TableCell(*cell) for cell in cells])
    return block


def test_n03_a_header_is_judged_with_the_value_stored_with_it():
    """Column and row headers give the model their stored value as data cells do: what the hash covers is what
    the model reads."""
    from indexer.security.elements import judgment_units

    block = _block((0, 0, 1, 1, "표시 머리글", "RAW_COLUMN", True), (1, 0, 1, 1, "행 머리글", "RAW_ROW", True),
                   (1, 1, 1, 1, "값", None, False))
    row = judgment_units(block.content)[1]
    assert "RAW_COLUMN" in row and "RAW_ROW" in row


def test_r09_4_a_row_beyond_the_input_is_not_assessed():
    """A row with its headers larger than the model input is never cut (#61 review N05): it is sent alone, and when
    the provider refuses it even alone the target is a failure (recorded: approval), never a complete assessment
    (#61 review N09: only that refusal, never the planned call size, makes a unit too large)."""
    import json
    from types import SimpleNamespace

    import httpx
    from indexer.contract.ingestion import SecurityAssessmentCriteria
    from indexer.security import AssessmentRequest, BaseInstructions
    from indexer.security.elements import judgment_units
    from indexer.security.gateway_assessor import GatewayAssessor

    sent = []

    class Gateway:
        def decide(self, call):
            return SimpleNamespace(model=SimpleNamespace(settings={"context_tokens": 2000, "max_output_tokens": 500}))

        def run(self, decision, call, operation):
            return operation(self)

        def complete(self, payload, timeout):
            items = json.loads(payload["messages"][1]["content"])["items"]
            sent.append([item["content"] for item in items])
            if sum(len(item["content"].encode()) for item in items) > 1500:
                request = httpx.Request("POST", "http://model/chat/completions")
                raise httpx.HTTPStatusError("too long", request=request, response=httpx.Response(
                    400, request=request, text="maximum context length exceeded"))
            return SimpleNamespace(value={"choices": [{"message": {"content": json.dumps(
                {"classification": "general", "findings": []})}}]}, usage=None)

    block = _block((0, 0, 1, 1, "계좌번호", None, True), (1, 0, 1, 1, "x" * 2000, None, False))
    request = AssessmentRequest(document_id="d1", trigger="upload", items=(block,),
                                document_policy={"external_transfer": "allowed", "policy_version": "p1"},
                                request_policy=None, base_instructions=BaseInstructions("b", "base"),
                                additional_instructions=None,
                                criteria=SecurityAssessmentCriteria(base_version="b",
                                                                    additional_instructions_version=None))
    reply = GatewayAssessor(Gateway())(request)
    assert reply.status == "failed" and reply.error.code == "SECURITY_INPUT_TOO_LARGE" and not reply.error.retryable
    header, row = judgment_units(block.content)
    # the block whole first (#61 review N09-1: the planned size never splits a target), then refused: its rows each
    # whole, and the row refused only alone, never cut
    assert sent == [[f"{header}\n{row}"], [header], [row]]

