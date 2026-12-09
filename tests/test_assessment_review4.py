"""#61 fourth review (N02-1, N03, N04, R09-4): the meaning of a result kept through merging, every value assessed as
it is provided, the call's lease guarding every record of its results, and the same guarantees on every split."""
from datetime import timedelta

from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import MarkerGateway, para
from tests.test_security_service import register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- N04 ---------------------------------------------------------------------------------------------------------

def test_n04_records_of_a_call_whose_lease_was_reclaimed_are_rejected(stores):
    """The call's lease expires and another worker takes the target while the model runs: none of the call's
    records — one per classification of its items — is written, whatever its own target."""
    from indexer.store.security.interface import assessment_target_key

    register(stores)
    items = [para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")]
    key = ("d1", assessment_target_key("d1", service(stores)._target(None, items)))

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


def test_n02_1_a_combination_means_the_same_split_or_not():
    from indexer.security.gateway_assessor import _combined

    general = {"classification": "general", "findings": []}
    assert _groups(TOGETHER, 2) == [("sensitive", [0, 1])]
    assert _groups(_combined([(TOGETHER, [0, 1]), (general, [2])], 3), 3) == [("general", [2]),
                                                                                ("sensitive", [0, 1])]
    assert _groups(_combined([(general, [0]), (TOGETHER, [1, 2])], 3), 3) == [("general", [0]),
                                                                               ("sensitive", [1, 2])]


def test_n02_1_an_output_that_does_not_explain_its_classification_is_no_result():
    import pytest
    from indexer.security.service import OutputInvalid, parse_output

    unexplained = {"classification": "sensitive", "findings": [],
                   "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "general"}]}
    unstated = {**TOGETHER, "findings": [{"category": "c", "reason": "r", "item_indexes": [0, 1]}]}
    understated = {**TOGETHER, "classification": "general"}
    for raw in (unexplained, unstated, understated):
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
    the model reads, whole or split."""
    from indexer.security.gateway_assessor import _item_parts

    block = _block((0, 0, 1, 1, "표시 머리글", "RAW_COLUMN", True), (1, 0, 1, 1, "행 머리글", "RAW_ROW", True),
                   (1, 1, 1, 1, "값", None, False))
    for budget in (None, 128):
        text = "\n".join(_item_parts(block.content, budget))
        assert "RAW_COLUMN" in text and "RAW_ROW" in text


def test_r09_4_a_cell_beyond_the_input_is_cut_with_its_headers_within_the_input():
    from indexer.security.gateway_assessor import _byte_size, _item_parts

    for value in ("가나다 " * 300, "x" * 1000):  # words, and one word longer than the input
        block = _block((0, 0, 1, 1, "계좌번호", None, True), (1, 0, 1, 1, value, None, False))
        parts = _item_parts(block.content, 512)
        assert all(_byte_size(part) <= 512 and "계좌번호" in part for part in parts)
        cut = [line.split("): ", 1)[1] for part in parts for line in part.splitlines() if line.startswith("1,0 (")]
        assert "".join(cut).replace(" ", "") == value.replace(" ", "")  # nothing of the value lost


def test_r09_4_a_value_whose_headers_exceed_the_input_is_not_assessed():
    """The headers a value needs do not fit the model input on their own: no part without them is sent, and the
    request is a failure (recorded: approval), never a complete assessment."""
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

    block = _block((0, 0, 1, 1, "긴머리글 " * 200, None, True), (1, 0, 1, 1, "x" * 2000, None, False))
    request = AssessmentRequest(document_id="d1", trigger="upload", items=(block,),
                                document_policy={"external_transfer": "allowed", "policy_version": "p1"},
                                request_policy=None, base_instructions=BaseInstructions("b", "base"),
                                additional_instructions=None,
                                criteria=SecurityAssessmentCriteria(base_version="b",
                                                                    additional_instructions_version=None))
    reply = GatewayAssessor(Gateway())(request)
    assert reply.status == "failed" and reply.error.code == "SECURITY_INPUT_TOO_SMALL" and not reply.error.retryable
    assert calls == []

