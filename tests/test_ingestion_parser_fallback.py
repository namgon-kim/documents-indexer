"""No usable document parser (contract 1.10 rule 4, 3.5 `deferred`): the first pass extracts text and tables from
the source structure or the PDF text layer only, defers what needs the parser and says so in
`DocumentProcessingState.quality_warnings` and `DocumentStatusView.warnings` (4.9). Transient provider errors
keep the retry path. Memory and PostgreSQL stores; the real gateway over a model registry with a mock transport.
"""
import io

from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.model_refs import TaskType
from indexer.contract.values import CoverageGapReason
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    ADMIN,
    USER,
    context,
    memory_world,
    pdf_bytes,
    postgres_world,
    registry_worlds,
)
from tests.support.models import model, provider
from tests.test_ingestion_flow import approve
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
PARSER_UNAVAILABLE_WARNING = "parser_unavailable_text_and_tables_only"  # stable, machine-readable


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
    assert PARSER_UNAVAILABLE_WARNING in state.quality_warnings
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.searchable and PARSER_UNAVAILABLE_WARNING in view.warnings


def test_no_registered_parser_extracts_the_text_layer_and_defers_scan_pages(no_parser):
    w = no_parser
    document_id = w.upload(pdf_bytes("Alpha page", "Beta page", "Gamma page", ""), name="r.pdf").document_id
    w.run()
    _assert_text_layer_fallback(w, document_id)
    assert w.models.http.requests == []


def test_denied_policy_with_only_an_external_parser_falls_back_without_a_call(external_parser):
    w = external_parser
    document_id = w.upload(pdf_bytes("Alpha page", "Beta page", "Gamma page", ""), name="r.pdf",
                           document_external_transfer="denied").document_id
    w.run()
    _assert_text_layer_fallback(w, document_id)
    assert w.models.http.requests == []  # nothing was sent to the external parser


def test_document_policy_without_a_usable_parser_falls_back_without_retry(world):
    calls = []

    def invoke(call, operation):
        calls.append(call)
        raise _Unavailable("EXTERNAL_PROCESSING_DISABLED")

    world.parser.invoke = invoke
    document_id = world.upload(pdf_bytes("Alpha page", "Beta page", "Gamma page", ""), name="p.pdf",
                               document_external_transfer="denied").document_id
    world.run()
    _assert_text_layer_fallback(world, document_id)
    assert len(calls) == 1


def test_transient_parser_failure_still_retries_and_adds_no_warning(world):
    attempts = []
    original = world.parser.invoke

    def invoke(call, operation):
        attempts.append(call)
        if len(attempts) == 1:
            raise _Unavailable("DEADLINE_EXCEEDED")
        return original(call, operation)

    world.parser.invoke = invoke
    world.parser.pages = {1: "text"}
    document_id = world.upload(pdf_bytes("text"), name="p.pdf").document_id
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
    w = no_parser
    document_id = w.upload(pdf_bytes(""), name="scan.pdf").document_id
    w.run()
    security = w.stores.security.get_state(document_id)
    assert security.assessment_state == "failed" and security.approval_state == "pending"
    assert w.phase(document_id) == "assessing_security"
    assert PARSER_UNAVAILABLE_WARNING in w.stores.documents.get_processing_state(document_id).quality_warnings
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.approval_state == "pending" and PARSER_UNAVAILABLE_WARNING in view.warnings
    approve(w, document_id)
    w.run()  # nothing can be extracted without a parser: the quality gate holds it, the warning stays
    assert w.phase(document_id) == "held_for_review" and _deferred_units(w, document_id) == {1}
    assert PARSER_UNAVAILABLE_WARNING in w.stores.documents.get_processing_state(document_id).quality_warnings


def test_scan_only_document_with_a_usable_parser_has_no_parser_warning(world):
    document_id = world.upload(pdf_bytes(""), name="scan.pdf").document_id
    world.run()
    assert world.stores.documents.get_processing_state(document_id).quality_warnings == []
    assert world.ingestion.control.status(context(USER), document_id).warnings == []


def _with_image(data: bytes, page_number: int) -> bytes:
    """`data` with a 1×1 image object drawn on `page_number`."""
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)
    image = DecodedStreamObject()
    image.set_data(b"\x00")
    image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                  NameObject("/Width"): NumberObject(1), NameObject("/Height"): NumberObject(1),
                  NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                  NameObject("/BitsPerComponent"): NumberObject(8)})
    page = writer.pages[page_number - 1]
    resources = page[NameObject("/Resources")].get_object()
    resources[NameObject("/XObject")] = DictionaryObject({NameObject("/Im1"): writer._add_object(image)})
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_images_on_text_pages_are_deferred_without_a_parser(no_parser):
    w = no_parser
    data = _with_image(pdf_bytes("Alpha page", "Beta page", "Gamma page", "Delta page"), 2)
    document_id = w.upload(data, name="i.pdf").document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    texts = {element.text for element in w.stores.models.list_elements(document_id, 1).items}
    assert {"Alpha page", "Beta page", "Gamma page", "Delta page"} <= texts
    assert _deferred_units(w, document_id) == {2}
    [page_two] = [unit for unit in w.stores.models.list_source_units(document_id, 1) if unit.ordinal == 2]
    body = next(item for item in page_two.evidence_coverage if item.evidence_kind == "body_text")
    assert body.extracted.state == "complete"  # the text layer was read; only the image waits for a parser
