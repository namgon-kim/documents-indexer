"""#61 third review (R02-2, R09-2, R09-3, N01, N02): generated representations as targets, the table context a
model input needs whatever its split, one check of model outputs, and results applied per assessed item."""
from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import para
from tests.test_security_service import FakeGateway, register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- N01 ---------------------------------------------------------------------------------------------------------

def test_n01_every_split_call_is_checked_like_a_single_reply():
    from indexer.security.gateway_assessor import _combined

    valid = {"classification": "general", "confidence": 0.8, "findings": []}
    assert _combined([({"classification": "general", "confidence": "invalid", "findings": []}, [0]),
                      (valid, [1])]) is None
    assert _combined([({"classification": "general", "confidence": 0.9, "findings": [
        {"category": "c", "reason": "r", "item_indexes": [1]}]}, [0]), (valid, [1])]) is None  # outside its call
    combined = _combined([({"classification": "sensitive", "confidence": 0.9, "findings": [
        {"category": "c", "reason": "r", "item_indexes": [0], "confidence": None}]}, [3]), (valid, [4])])
    assert combined == {"classification": "sensitive", "confidence": 0.8,
                        "findings": [{"category": "c", "reason": "r", "item_indexes": [3], "confidence": None}]}


def test_n01_an_invalid_split_output_is_a_failed_assessment(stores):
    """Split or not, an output outside the format is the same failure (recorded, needs approval)."""
    from indexer.security import AssessorReply

    register(stores)
    reply = AssessorReply(status="output", output={"classification": "general", "confidence": "invalid",
                                                   "findings": []})
    service(stores, FakeGateway(reply)).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)
    [record] = stores.security.list_assessments("d1")
    assert record.execution_status == "failed" and record.error.code == "SECURITY_OUTPUT_INVALID"
