"""Reprocessing only the unprocessed ranges (issue #57, contract 3.12 `scope = unprocessed`): the parser reads only
what the extraction that made the active generation left unread; what was read is reused, nothing of the earlier
failures is carried over, and the document model and its publication are a whole new generation as for any
reprocess."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from indexer.contract.jobs import JobKind
from indexer.ingestion.errors import IngestionError

from tests.support.contract_suite import implementations
from tests.support.ingestion import USER, context, docx_bytes, memory_world, pdf_bytes, postgres_world
from tests.test_native_image_reading import INVOICE, LOGO, _docx

world = implementations(memory=memory_world, postgres=postgres_world)


class _NoModel(Exception):
    """What the gateway raises when no model passes the decision rules (`MODEL_UNAVAILABLE`)."""
    error = SimpleNamespace(code="MODEL_UNAVAILABLE", message="no parser", retryable=False)


def _no_parser(w):
    def refuse(*args, **kwargs):
        raise _NoModel()
    w.parser.decide, w.parser.invoke = refuse, refuse


def _reprocess(w, document_id, **options):
    return w.ingestion.control.reprocess(context(USER), document_id, reason="user_request", scope="unprocessed",
                                         **options)


def _extracts(w, document_id):
    return [job for job in w.stores.jobs.list_for_document(document_id) if job.job.job_kind == JobKind.EXTRACT]


def _generation(w, document_id):
    return w.stores.publication.generation_state(document_id).active_generation


def _texts(w, document_id):
    generation = _generation(w, document_id)
    return {element.text for element in w.stores.models.list_elements(document_id, generation).items if element.text}


def _upload_with_a_page_the_parser_failed(w):
    w.parser.pages = {1: "one", 2: "scan two", 3: "three"}
    w.parser.failed = {2}
    document_id = w.upload(pdf_bytes("one", "", "three"), name="p.pdf").document_id
    w.run()
    return document_id


def test_only_the_page_the_parser_failed_is_read_again_and_the_rest_is_reused(world):
    document_id = _upload_with_a_page_the_parser_failed(world)
    before = _generation(world, document_id)
    assert "scan two" not in _texts(world, document_id)
    assert world.ingestion.control.status(context(USER), document_id).reading.unprocessed == 1
    sent = len(world.parser.sent)
    world.parser.failed = set()
    assert _reprocess(world, document_id)["accepted"]
    world.run()
    assert world.parser.sent[sent:] == [("pdf", (2,))]  # pages 1 and 3 were not read again
    assert _generation(world, document_id) > before  # a whole new generation, published as any reprocess
    assert {"one", "scan two", "three"} <= _texts(world, document_id)
    view = world.ingestion.control.status(context(USER), document_id)
    assert view.reading.unprocessed == 0 and view.reading.units.failed == 0


def test_what_a_reprocess_read_is_reused_by_the_next_one(world):
    from indexer.ingestion.quality import QualityPolicy

    world.ingestion.runtime.settings = replace(world.ingestion.runtime.settings,
                                               quality=QualityPolicy(1.0, 1.0, "publish_with_warnings"))
    world.parser.pages = {1: "one", 2: "scan two", 3: "scan three"}
    world.parser.failed = {2, 3}
    document_id = world.upload(pdf_bytes("one", "", ""), name="p.pdf").document_id
    world.run()
    sent = len(world.parser.sent)
    world.parser.failed = {3}  # page 2 reads now, page 3 still fails
    _reprocess(world, document_id)
    world.run()
    assert world.parser.sent[sent:] == [("pdf", (2, 3))] or world.parser.sent[sent:] == [("pdf", (2,)), ("pdf", (3,))]
    assert "scan two" in _texts(world, document_id)
    sent = len(world.parser.sent)
    world.parser.failed = set()
    _reprocess(world, document_id)
    world.run()
    assert world.parser.sent[sent:] == [("pdf", (3,))]  # the page read by the first reprocess is not read again
    assert {"scan two", "scan three"} <= _texts(world, document_id)


def test_nothing_newly_read_keeps_the_active_generation(world):
    document_id = _upload_with_a_page_the_parser_failed(world)
    before = _generation(world, document_id)  # page 2 still fails
    _reprocess(world, document_id)
    world.run()
    assert _generation(world, document_id) == before
    assert _extracts(world, document_id)[-1].result["unchanged"] is True
    status = world.ingestion.control.reprocess_status(world.ingestion.control.facts(document_id))
    assert status.state == "completed"
    assert world.ingestion.control.status(context(USER), document_id).searchable  # still searchable as before
    # the earlier failure is not carried over as a failure of the new job: it is read again at the next request
    world.parser.failed = set()
    _reprocess(world, document_id)
    world.run()
    assert "scan two" in _texts(world, document_id)


def test_a_document_with_nothing_unprocessed_refuses_with_the_reason(world):
    world.parser.pages = {1: "one"}
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    world.run()
    with pytest.raises(IngestionError) as refused:
        _reprocess(world, document_id)
    assert refused.value.error.code == "CAPABILITY_UNAVAILABLE" and "범위가 없습니다" in refused.value.error.message
    assert world.ingestion.control.status(context(USER), document_id).reading.unprocessed == 0


def test_without_a_parser_the_policy_allows_the_request_is_refused_and_the_status_says_why(world):
    document_id = _upload_with_a_page_the_parser_failed(world)
    _no_parser(world)
    reading = world.ingestion.control.status(context(USER), document_id).reading
    why = "문서의 데이터 정책을 만족하면서 지금 쓸 수 있는 문서 분석 모델이 없습니다."
    assert reading.unprocessed == 1 and reading.reprocess_unavailable == why
    with pytest.raises(IngestionError) as refused:
        _reprocess(world, document_id)
    assert refused.value.error.code == "CAPABILITY_UNAVAILABLE" and refused.value.error.message == "미처리 범위를 다시 처리할 수 없습니다: " + why
    assert len(_extracts(world, document_id)) == 1  # nothing was enqueued, and it is not turned into a full run


@pytest.mark.parametrize("options", [{"region_ids": ["rg_x"]}, {"requested_route": "layout_analysis"},
                                     {"from_step": "extract"}, {"model_selection": {"embedding": ["m"]}}])
def test_the_scope_cannot_be_combined_with_region_route_step_or_model(world, options):
    document_id = _upload_with_a_page_the_parser_failed(world)
    with pytest.raises(IngestionError) as refused:
        _reprocess(world, document_id, **options)
    assert refused.value.error.code == "INVALID_REQUEST"


def test_the_pictures_of_a_document_left_unread_are_the_ones_read_again(world):
    from tests.test_native_image_reading import BAD

    world.ingestion.runtime.settings = replace(world.ingestion.runtime.settings, layout_unit_attempts=1)
    world.parser.figures = {LOGO: "company logo", INVOICE: "invoice total"}
    original = world.parser._parse

    def parse(request):
        if world.parser.held(request)[1] == INVOICE:
            raise BAD
        return original(request)

    world.parser._parse = parse
    document_id = world.upload(_docx(LOGO, INVOICE), name="p.docx").document_id
    world.run()
    assert "invoice total" not in _texts(world, document_id)
    world.parser._parse = original
    sent = len(world.parser.sent)
    _reprocess(world, document_id)
    world.run()
    assert [held for kind, held in world.parser.sent[sent:] if kind == "png"] == [INVOICE]  # the logo was reused
    assert {"company logo", "invoice total"} <= _texts(world, document_id)


def test_a_document_without_a_parser_call_has_nothing_to_reprocess(world):
    document_id = world.upload(docx_bytes("본문"), name="p.docx").document_id
    world.run()
    with pytest.raises(IngestionError) as refused:
        _reprocess(world, document_id)
    # no plan or results were kept: nothing to reuse, and the whole document is not read in their place
    assert refused.value.error.code == "CAPABILITY_UNAVAILABLE" and "저장돼 있지" in refused.value.error.message
    assert len(_extracts(world, document_id)) == 1


# --- the API: the list filter and the operator's bulk request ---------------------------------------------------


from tests.support.api import error_of
from tests.support.ingestion import ADMIN
from tests.test_api_documents import api  # noqa: F401  (the fixture)


def test_the_list_finds_documents_with_unprocessed_ranges_and_the_operator_requests_them_in_bulk(api, world):  # noqa: F811
    world.parser.pages = {1: "one", 2: "scan two", 3: "three"}
    world.parser.failed = {2}
    left = world.upload(pdf_bytes("one", "", "three"), name="p.pdf").document_id
    world.run()
    whole = world.upload(docx_bytes("본문"), name="w.docx").document_id
    world.run()

    everything = {item["status"]["document_id"] for item in api.get("/v1/documents", ADMIN).json()["items"]}
    only = api.get("/v1/documents?unprocessed=true", ADMIN).json()["items"]
    assert {left, whole} <= everything and [item["status"]["document_id"] for item in only] == [left]
    assert only[0]["status"]["reading"]["unprocessed"] == 1

    error_of(api.send("POST", "/v1/documents/reprocess-unprocessed", USER, document_ids=[left]), 403, "PERMISSION_DENIED")
    world.parser.failed = set()
    results = api.send("POST", "/v1/documents/reprocess-unprocessed", ADMIN, document_ids=[left, whole]).json()["results"]
    by_id = {item["document_id"]: item for item in results}
    assert by_id[left]["accepted"] is True
    assert by_id[whole]["accepted"] is False and by_id[whole]["error"]["code"] == "CAPABILITY_UNAVAILABLE"
    world.run()
    assert "scan two" in _texts(world, left)
