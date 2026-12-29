"""No usable document parser (contract 1.10 rule 4, 3.5 `deferred`): the first pass extracts text and tables from
the source structure or the PDF text layer only, defers what needs the parser and says so in
`DocumentProcessingState.quality_warnings` and `DocumentStatusView.warnings` (4.9). Transient provider errors
keep the retry path. Memory and PostgreSQL stores; the real gateway over a model registry with a mock transport.
"""

import pytest
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.model_refs import TaskType
from indexer.contract.values import CoverageGapReason
from indexer.ingestion.errors import IngestionError

from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    ADMIN,
    USER,
    context,
    memory_world,
    pdf_bytes,
    postgres_world,
    registry_worlds,
    use_mode,
    with_image,
)
from tests.support.models import model, provider
from tests.test_ingestion_publication import _Unavailable


def _nothing_registered(models):
    pass


def _external_parser_only(models):
    models.service.put_provider(provider("up", provider_kind="upstage", base_url="https://parser.example/v1"),
                                credential="sk-test")
    models.service.put_model(model("parser-1", "up", model_type="document_parser"))
    models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN, None)


no_parser = implementations(**dict(zip(("memory", "postgres"), registry_worlds(_nothing_registered),
                                       strict=True)))
external_parser = implementations(**dict(zip(("memory", "postgres"), registry_worlds(_external_parser_only),
                                             strict=True)))
world = implementations(memory=memory_world, postgres=postgres_world)
# stable, machine-readable: one per reader that had no usable model
LAYOUT_WARNING = "layout_analysis_unavailable"
OCR_WARNING = "ocr_unavailable"
WHOLE = {"whole_document": True}  # these tests are about the whole-document parser being unusable: they ask for it


def _deferred_units(w, document_id) -> set[int]:
    units = w.stores.models.list_source_units(document_id, 1)
    return {unit.ordinal for unit in units for coverage in unit.evidence_coverage
            if CoverageGapReason.DEFERRED in coverage.extracted.reasons}


def _assert_text_layer_fallback(w, document_id):
    assert w.phase(document_id) == "basic_published"
    texts = [element.text for element in w.stores.models.list_elements(document_id, 1).items]
    assert {"Alpha page", "Beta page", "Gamma page"} <= set(texts)
    assert _deferred_units(w, document_id) == {4}  # the page without a text layer waits for a parser
    state = w.stores.documents.get_processing_state(document_id)
    assert LAYOUT_WARNING in state.quality_warnings and OCR_WARNING not in state.quality_warnings
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.searchable and LAYOUT_WARNING in view.warnings


def test_no_registered_parser_extracts_the_text_layer_and_defers_scan_pages(no_parser):
    w = no_parser
    document_id = w.upload(pdf_bytes("Alpha page", "Beta page", "Gamma page", ""), name="r.pdf",
                           page_ocr=WHOLE).document_id
    w.run()
    _assert_text_layer_fallback(w, document_id)
    assert w.models.http.requests == []


def test_denied_policy_with_only_an_external_parser_refuses_the_whole_document_parser_and_makes_no_call(external_parser):
    w = external_parser
    pages = pdf_bytes("Alpha page", "Beta page", "Gamma page", "")
    with pytest.raises(IngestionError) as error:  # it would send every page outside: told at the request
        w.upload(pages, name="r.pdf", document_external_transfer="denied", page_ocr=WHOLE)
    assert error.value.code == "EXTERNAL_PROCESSING_DISABLED"
    document_id = w.upload(pages, name="r.pdf", document_external_transfer="denied").document_id  # the default reading
    w.run()
    assert w.phase(document_id) == "basic_published"
    texts = [element.text for element in w.stores.models.list_elements(document_id, 1).items]
    assert {"Alpha page", "Beta page", "Gamma page"} <= set(texts)  # read from the source
    assert w.models.http.requests == []  # nothing was sent to the external parser


def test_document_policy_without_a_usable_parser_falls_back_without_retry(world):
    calls = []

    def invoke(call, operation):
        calls.append(call)
        raise _Unavailable("EXTERNAL_PROCESSING_DISABLED")

    world.parser.invoke = invoke
    document_id = world.upload(pdf_bytes("Alpha page", "Beta page", "Gamma page", ""), name="p.pdf",
                               document_external_transfer="denied", page_ocr=WHOLE).document_id
    world.run()
    _assert_text_layer_fallback(world, document_id)
    assert len(calls) == 1


def test_transient_parser_failure_still_retries_and_adds_no_warning(world):
    attempts = []
    original = world.parser.invoke

    def invoke(call, operation):
        attempts.append(call)
        if len(attempts) == 1:
            raise _Unavailable("DEPENDENCY_UNAVAILABLE")
        return original(call, operation)

    world.parser.invoke = invoke
    world.parser.pages = {1: "text", 2: "scanned text"}
    document_id = world.upload(pdf_bytes("text", ""), name="p.pdf").document_id
    world.run()
    [extract] = [job for job in world.stores.jobs.list_for_document(document_id)
                 if job.job.job_kind == JobKind.EXTRACT]
    assert extract.status == JobStatus.RETRY_WAIT and world.phase(document_id) == "extracting"
    world.clock.advance(minutes=1)
    world.run()
    assert world.phase(document_id) == "basic_published" and len(attempts) == 2
    assert world.stores.documents.get_processing_state(document_id).quality_warnings == []
    assert world.ingestion.control.status(context(USER), document_id).warnings == []


def test_scan_only_document_waits_for_approval_and_shows_the_parser_warning(no_parser):
    """Nothing can be read without a parser (3.13 #51: the extraction comes first): the judgment fails, the document
    waits for approval, the quality gate holds it, and the status tells why nothing was extracted."""
    w = no_parser
    document_id = w.upload(pdf_bytes(""), name="scan.pdf", page_ocr=WHOLE).document_id
    w.run()
    security = w.stores.security.get_state(document_id)
    assert security.assessment_state == "failed" and security.approval_state == "pending"
    assert w.phase(document_id) == "held_for_review" and _deferred_units(w, document_id) == {1}
    assert LAYOUT_WARNING in w.stores.documents.get_processing_state(document_id).quality_warnings
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.approval_state == "pending" and LAYOUT_WARNING in view.warnings
    assert OCR_WARNING not in view.warnings


def test_scan_only_document_with_a_usable_parser_has_no_parser_warning(world):
    document_id = world.upload(pdf_bytes(""), name="scan.pdf", page_ocr=WHOLE).document_id
    world.run()
    for warnings in (world.stores.documents.get_processing_state(document_id).quality_warnings,
                     world.ingestion.control.status(context(USER), document_id).warnings):
        assert not {LAYOUT_WARNING, OCR_WARNING} & set(warnings)


def test_images_on_text_pages_are_deferred_without_a_parser(no_parser):
    w = no_parser
    data = with_image(pdf_bytes("Alpha page", "Beta page", "Gamma page", "Delta page"), 2)
    document_id = w.upload(data, name="i.pdf").document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    texts = {element.text for element in w.stores.models.list_elements(document_id, 1).items}
    assert {"Alpha page", "Beta page", "Gamma page", "Delta page"} <= texts
    assert _deferred_units(w, document_id) == {2}
    warnings = w.stores.documents.get_processing_state(document_id).quality_warnings
    assert OCR_WARNING in warnings and LAYOUT_WARNING not in warnings  # nothing asked for the document analysis
    [page_two] = [unit for unit in w.stores.models.list_source_units(document_id, 1) if unit.ordinal == 2]
    body = next(item for item in page_two.evidence_coverage if item.evidence_kind == "body_text")
    assert body.extracted.state == "complete"  # the text layer was read; only the image waits for a parser


def test_each_reader_without_a_model_is_warned_of_by_its_own_code(no_parser):
    w = no_parser
    data = with_image(pdf_bytes("Alpha page", "Beta page"), 2)
    document_id = w.upload(data, name="b.pdf", page_ocr=WHOLE).document_id
    w.run()
    warnings = w.stores.documents.get_processing_state(document_id).quality_warnings
    assert {LAYOUT_WARNING, OCR_WARNING} <= set(warnings)
    why = "문서의 데이터 정책을 만족하면서 지금 쓸 수 있는 문서 분석 모델과 이미지 분석 모델이 없습니다."
    assert w.ingestion.control.status(context(USER), document_id).reading.reprocess_unavailable == why


def test_a_scan_read_by_its_picture_alone_warns_of_the_image_analysis_model_only(no_parser):
    w = no_parser
    document_id = w.upload(with_image(pdf_bytes(""), 1), name="scan.pdf").document_id
    w.run()
    warnings = w.stores.documents.get_processing_state(document_id).quality_warnings
    assert OCR_WARNING in warnings and LAYOUT_WARNING not in warnings


def test_without_a_gateway_only_a_reader_that_left_something_unread_is_warned_of(world):
    world.ingestion.runtime.gateway = None
    world.whole_by_default = False
    text = world.upload(pdf_bytes("Alpha page"), name="t.pdf").document_id
    pictured = world.upload(with_image(pdf_bytes("Beta page"), 1), name="i.pdf").document_id
    world.run()
    state = world.stores.documents.get_processing_state
    assert not {LAYOUT_WARNING, OCR_WARNING} & set(state(text).quality_warnings)
    assert [code for code in state(pictured).quality_warnings if code.endswith("_unavailable")] == [OCR_WARNING]


@pytest.mark.parametrize("data, name, page_ocr, expected", [
    (pdf_bytes(""), "scan.pdf", WHOLE, [LAYOUT_WARNING]),
    (with_image(pdf_bytes(""), 1), "scan.pdf", None, [OCR_WARNING]),
    (pdf_bytes(""), "blank.pdf", None, []),
    (b"\n", "empty.csv", None, []),
], ids=["whole-document", "scan-picture", "blank-page", "empty-csv"])
def test_the_content_mode_warns_before_extraction_only_of_what_there_is_to_read(no_parser, data, name, page_ocr,
                                                                                expected):
    w = no_parser
    use_mode(w.stores, "content")
    w.whole_by_default = False
    document_id = w.upload(data, name=name, page_ocr=page_ocr).document_id
    w.run()
    assert w.phase(document_id) == "assessing_security"  # nothing was extracted: these are the assessment's warnings
    assert w.stores.documents.get_processing_state(document_id).quality_warnings == expected
