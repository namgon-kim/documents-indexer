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
    """Each item's own result, gathered from its calls, is what a single call gives (#61 review N05)."""
    from indexer.security.gateway_assessor import _gathered

    one = {"classification": "sensitive", "confidence": 0.9,
           "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "sensitive"},
                     {"index": 2, "classification": "general"}],
           "findings": [{"category": "c", "reason": "r", "item_indexes": [1], "classification": "sensitive"}]}
    first = {"classification": "sensitive", "confidence": 0.9,
             "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "sensitive"}],
             "findings": [{"category": "c", "reason": "r", "item_indexes": [1], "classification": "sensitive"}]}
    general = {"classification": "general", "confidence": 0.9, "findings": []}
    expected = [("general", [0, 2]), ("sensitive", [1])]
    assert _groups(one, 3) == _groups(_gathered([(one, [0, 1, 2])], 3), 3) == expected
    assert _groups(_gathered([(first, [0, 1]), (general, [2])], 3), 3) == expected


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
    """A row with its headers larger than the model input is never cut (#61 review N05): nothing of it is sent,
    and the request is a failure (recorded: approval), never a complete assessment."""
    import json
    from types import SimpleNamespace

    from indexer.contract.ingestion import SecurityAssessmentCriteria
    from indexer.security import AssessmentRequest, BaseInstructions
    from indexer.security.gateway_assessor import GatewayAssessor

    calls = []

    class Gateway:
        def decide(self, call):
            return SimpleNamespace(model=SimpleNamespace(settings={"context_tokens": 2000, "max_output_tokens": 500}))

        def run(self, decision, call, operation):
            calls.append(call)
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
    assert calls == []

