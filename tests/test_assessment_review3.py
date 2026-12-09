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
                      (valid, [1])], 2) is None
    assert _combined([({"classification": "general", "confidence": 0.9, "findings": [
        {"category": "c", "reason": "r", "item_indexes": [1]}]}, [0]), (valid, [1])], 2) is None  # outside its call
    assert _combined([(valid, [0])], 2) is None  # an item without any result
    combined = _combined([({"classification": "sensitive", "confidence": 0.9, "findings": [
        {"category": "c", "reason": "r", "item_indexes": [0], "confidence": None}]}, [0]), (valid, [1])], 2)
    assert combined == {"classification": "sensitive", "confidence": 0.8,
                        "items": [{"index": 0, "classification": "sensitive", "confidence": 0.9},
                                  {"index": 1, "classification": "general", "confidence": 0.8}],
                        "findings": [{"category": "c", "reason": "r", "item_indexes": [0], "confidence": None}]}


def test_n01_an_invalid_split_output_is_a_failed_assessment(stores):
    """Split or not, an output outside the format is the same failure (recorded, needs approval)."""
    from indexer.security import AssessorReply

    register(stores)
    reply = AssessorReply(status="output", output={"classification": "general", "confidence": "invalid",
                                                   "findings": []})
    service(stores, FakeGateway(reply)).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)
    [record] = stores.security.list_assessments("d1")
    assert record.execution_status == "failed" and record.error.code == "SECURITY_OUTPUT_INVALID"


# --- N02 ---------------------------------------------------------------------------------------------------------

def _query(svc, *items, run_id="r1"):
    from tests.test_security_service import context

    return svc.ensure_assessed("d1", list(items), "query", context(USER), generation=1, run_id=run_id).statuses


def _published(stores):
    register(stores)
    service(stores, FakeGateway()).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)


def test_n02_an_item_is_provided_on_its_own_result_whatever_its_batch(stores):
    """A general item called with a sensitive one is provided; only the sensitive one is refused, and only it is
    remembered as refused for the run."""
    from tests.test_assessment_review import MarkerGateway

    _published(stores)
    gateway = MarkerGateway()
    svc = service(stores, gateway)
    product, personal = para("u2", 1, "제품 설명"), para("u2", 2, "기밀 개인정보")
    assert _query(svc, product, personal) == ("provisionable", "withheld") and len(gateway.calls) == 1
    recorded = stores.security.list_assessments("d1")[-1]
    assert [item.content_hash for item in recorded.target.items] == [product.content_hash]  # only general data
    assert _query(svc, product, personal) == ("provisionable", "withheld") and len(gateway.calls) == 1


def test_n02_items_sensitive_only_together_are_restricted_together(stores):
    from indexer.security import AssessorReply

    _published(stores)
    together = AssessorReply(status="output", output={
        "classification": "sensitive", "confidence": 0.9,
        "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "general"},
                  {"index": 2, "classification": "general"}],
        "findings": [{"category": "combination", "reason": "r", "item_indexes": [0, 1]}]})
    name, number, other = para("u2", 1, "성명"), para("u2", 2, "번호"), para("u2", 3, "무관한 내용")
    assert _query(service(stores, FakeGateway(together)), name, number, other) == (
        "withheld", "withheld", "provisionable")


def test_n02_an_upload_records_each_items_own_classification(stores):
    """One call, one record per classification: the approval rests on the sensitive items' record only."""
    from tests.test_assessment_review import MarkerGateway

    register(stores)
    product, personal = para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")
    service(stores, MarkerGateway()).assess("d1", [product, personal], trigger="upload", requested_by=USER)
    records = {record.classification: record for record in stores.security.list_assessments("d1")}
    assert set(records) == {"general", "sensitive"}
    assert [item.content_hash for item in records["sensitive"].target.items] == [personal.content_hash]
    state = stores.security.get_state("d1")
    assert state.approval_state == "pending" and state.approval_basis_assessment_ids == [
        records["sensitive"].assessment_id]


def test_n02_a_batch_result_without_item_results_is_not_taken_for_its_items(stores):
    from indexer.security import AssessorReply

    register(stores)
    batch_only = AssessorReply(status="output", output={"classification": "general", "findings": []})
    service(stores, FakeGateway(batch_only)).assess(
        "d1", [para("u1", 1, "가"), para("u1", 2, "나")], trigger="upload", requested_by=USER)
    [record] = stores.security.list_assessments("d1")
    assert record.execution_status == "failed" and record.error.code == "SECURITY_OUTPUT_INVALID"


def test_n02_a_resumed_reassessment_finds_the_records_of_each_classification(stores):
    from tests.test_assessment_review import MarkerGateway

    register(stores)
    items = [para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")]
    service(stores, MarkerGateway()).assess("d1", items, trigger="upload", requested_by=USER)
    first = MarkerGateway()
    service(stores, first).assess("d1", items, trigger="reprocess", requested_by=USER, reassessment_id="job-1")
    again = MarkerGateway()
    service(stores, again).assess("d1", items, trigger="reprocess", requested_by=USER, reassessment_id="job-1")
    assert len(first.calls) == 1 and again.calls == []
    assert len(stores.security.list_assessments("d1")) == 4  # two classifications, twice (upload, re-assessment)

