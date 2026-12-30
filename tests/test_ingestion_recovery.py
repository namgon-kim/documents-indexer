"""Failure, retry and race paths of the ingestion core (review R01–R11).

- R01: an approval and the resume signal (`extract`) are one transaction.
- R02: a transient provider error of an upload assessment is retried by the job; only the last attempt records
  the final assessment failure.
- R03: `assessment_coverage` stays `partial` while content of the document was not assessed (images of text
  pages, content the layout parser read differently from the text layer).
- R04: a pause that is lifted between the checkpoint and the park leaves the job leasable.
- R05: the publication commit holds the security state, so a concurrent assessment waits for it.
- R06: a parser result of a worker whose lease was reclaimed is not reused by the next worker.
- R07: an accepted control request and its change event are one transaction.
- R03-1: the coverage refresh after extraction keeps the earlier unconfirmed units and adds failed pages.
- R08: the coverage refresh writes under the job's fence.
- R09: a generation write that waited for the seal sees the seal.
- R10: an omitted upload collection is the single allowed one (D-10); anything else is `INVALID_REQUEST`.
- R11: concurrent retries of a failed document enqueue one `inspect`.
"""
import io
import json
import threading
import zipfile
from types import SimpleNamespace

import psycopg
import pytest
from indexer.contract.errors import make_error
from indexer.contract.ingestion import ApprovalState, FailureReason, UserAction
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.values import Completeness
from indexer.ingestion import upload as upload_module
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.failures import DocumentFailed, JobStopped, RetryLater
from indexer.ingestion.model_build import BuildOptions
from indexer.ingestion.scheduler.runner import IngestWorker
from indexer.ingestion.upload import UploadRequest
from indexer.ingestion.workers import extract
from indexer.ingestion.workers.context import JobContext
from indexer.security.gateway_assessor import GatewayAssessor
from indexer.store.base import new_uuid7
from indexer.store.errors import StoreError
from indexer.store.security.interface import lease_key_of

from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    ADMIN,
    SETTINGS,
    USER,
    context,
    docx_bytes,
    memory_world,
    pdf_bytes,
    postgres_world,
    with_image,
)
from tests.support.races import lock_watch
from tests.support.stores import change_events

world = implementations(memory=memory_world, postgres=postgres_world)


def approve(w, document_id, decision="approved"):
    state = w.stores.security.get_state(document_id)
    return w.ingestion.security.decide(context(ADMIN), document_id, state.approval_basis_assessment_ids,
                                       state.state_version, decision, "checked")


def run_jobs(w, count: int) -> None:
    worker = w.ingestion.worker(owner="w")
    for _ in range(count):
        worker.run_once()


# --- R01 --------------------------------------------------------------------------------------------------


def test_approval_is_not_kept_when_the_resume_signal_fails(world, monkeypatch):
    document_id = world.upload(docx_bytes("기밀 계약 조건")).document_id
    world.run()
    assert world.phase(document_id) == "assessing_security"

    def crash(*args):
        raise RuntimeError("process died before the extract job was enqueued")

    monkeypatch.setattr(world.ingestion.control, "on_approved", crash)
    with pytest.raises(RuntimeError):
        approve(world, document_id)
    assert world.stores.security.get_state(document_id).approval_state == ApprovalState.PENDING
    monkeypatch.undo()
    approve(world, document_id)  # the same request is accepted again
    world.run()
    assert world.phase(document_id) == "basic_published"


# --- R02 --------------------------------------------------------------------------------------------------


class _Transient(Exception):
    def __init__(self):
        super().__init__("provider unavailable")
        self.error = make_error("DEPENDENCY_UNAVAILABLE", "공급자에 연결하지 못했습니다.")


class _FlakyGateway:
    """The gateway seen by `GatewayAssessor`: `failures` calls fail transiently, then it answers `general`."""

    def __init__(self, failures: int):
        self.failures, self.calls = failures, 0

    def decide(self, call):
        return None

    def request_only_restriction(self, call):
        return False

    def run(self, decision, call, operation):
        self.calls += 1
        if self.calls <= self.failures:
            raise _Transient()
        return SimpleNamespace(value=operation(self), usage=None)

    @staticmethod
    def complete(payload, timeout):
        count = len(json.loads(payload["messages"][1]["content"])["items"])
        answer = {"classification": "general", "confidence": 0.9, "findings": [],
                  "items": [{"index": index, "classification": "general"} for index in range(count)]}
        return {"choices": [{"message": {"content": json.dumps(answer)}}]}


def _use_gateway_assessor(w, gateway) -> None:
    w.ingestion.security._assessor = GatewayAssessor(gateway)


def _run_with_backoff(w, rounds: int = 6) -> None:
    for _ in range(rounds):
        w.run()
        w.clock.advance(minutes=30)


def test_transient_assessment_error_is_retried_by_the_job(world):
    gateway = _FlakyGateway(failures=1)
    _use_gateway_assessor(world, gateway)
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    _run_with_backoff(world)
    security = world.stores.security.get_state(document_id)
    assert security.approval_state == ApprovalState.NOT_REQUIRED and security.assessment_state != "failed"
    assert [assessment.execution_status for assessment in world.stores.security.list_assessments(document_id)] == [
        "succeeded"]
    assert world.phase(document_id) == "basic_published" and gateway.calls == 2


def test_exhausted_assessment_retries_record_the_final_failure(world):
    gateway = _FlakyGateway(failures=100)
    _use_gateway_assessor(world, gateway)
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    _run_with_backoff(world)
    retries = world.ingestion.runtime.settings.retry.max_attempts
    assert gateway.calls == retries  # every job attempt, the last one recorded
    security = world.stores.security.get_state(document_id)
    assert security.assessment_state == "failed" and security.approval_state == ApprovalState.PENDING
    assert world.phase(document_id) == "assessing_security"


def test_an_assessment_failure_without_a_job_retry_is_final():
    gateway = _FlakyGateway(failures=1)
    request = SimpleNamespace(items=[SimpleNamespace(content={"text": "x"}, evidence_kind="body_text")],
                              request_policy=None,
                              document_policy=None, document_id="d", trigger="upload", defer_transient=False, holds=None,
                              base_instructions=SimpleNamespace(text="b"), additional_instructions=None)
    reply = GatewayAssessor(gateway)(request)
    assert reply.status == "failed" and reply.error.code == "DEPENDENCY_UNAVAILABLE"


# --- R03 --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize('has_attachment', [False, True])
def test_unlocated_hwp_attachment_keeps_all_sections_unconfirmed(has_attachment):
    from indexer.contract.documents import DocumentFormat
    from indexer.contract.enums import SourceLayer
    from indexer.contract.source_units import SourceUnitKind
    from indexer.ingestion.parser_output import UnitSpec
    from indexer.ingestion.routes.local import LocalContent
    from indexer.ingestion.workers.extract import coverage_of_generation
    from indexer.ingestion.workers.inspect import source_units
    from indexer.ingestion.workers.local_reading import build_or_fail, local_output

    document_id = 'hwp-document'
    document = SimpleNamespace(format=DocumentFormat.HWP)
    units = source_units(document_id, [UnitSpec(SourceUnitKind.SECTION, 1, source_layer=SourceLayer.NATIVE_STRUCTURE),
                                       UnitSpec(SourceUnitKind.SECTION, 2, source_layer=SourceLayer.NATIVE_STRUCTURE)])
    elements = [{'category': 'paragraph', 'content': {'text': f'본문 {section}', 'html': ''},
                 'source_location': {'kind': 'hwp_paragraph', 'section': section, 'paragraph': 0},
                 '_origin': 'native_extraction'} for section in range(2)]
    content = LocalContent('native_hwp', elements, True, {'unlocated_attachments': has_attachment})
    build = build_or_fail(local_output(document_id, document.format, content, units),
                          BuildOptions(generation=1, attempt_id=new_uuid7()))
    every = {unit.source_unit_id for unit in units}
    coverage = coverage_of_generation(document_id, build, units, every, (), None, content, (), set())  # all judged
    ranges = {unit_id for item in coverage.unconfirmed_ranges or () for unit_id in item.source_unit_ids}
    assert (coverage.state, ranges) == (('partial', every) if has_attachment else ('complete', set()))


def test_many_docx_images_are_published_with_partial_security_coverage(world):
    from docx import Document
    from PIL import Image

    image = io.BytesIO()
    Image.new('RGB', (8, 8), 'white').save(image, format='PNG')
    document = Document()
    document.add_paragraph('본문')
    document.add_table(rows=1, cols=1).cell(0, 0).text = '표 내용'
    for _ in range(101):
        document.add_paragraph().add_run().add_picture(io.BytesIO(image.getvalue()))
    data = io.BytesIO()
    document.save(data)
    document_id = world.upload(data.getvalue(), name='images.docx').document_id
    world.run()
    assert world.phase(document_id) == 'basic_published'
    assert world.stores.security.get_state(document_id).assessment_coverage.state == 'partial'


def _unconfirmed_pages(w, document_id) -> set[int]:
    coverage = w.stores.security.get_state(document_id).assessment_coverage
    units = {unit.source_unit_id: unit.ordinal for unit in w.stores.documents.list_source_units(document_id)}
    return {units[unit_id] for source_range in coverage.unconfirmed_ranges for unit_id in source_range.source_unit_ids}


def test_images_of_a_text_page_leave_the_page_unassessed(world):
    world.parser.pages = {1: "Quarterly report", 2: "Annex"}
    data = with_image(pdf_bytes("Quarterly report", "Annex"), 1)
    document_id = world.upload(data, name="r.pdf").document_id
    run_jobs(world, 2)  # inspect, assess
    coverage = world.stores.security.get_state(document_id).assessment_coverage
    assert coverage.state == "partial" and _unconfirmed_pages(world, document_id) == {1}


# --- R04 --------------------------------------------------------------------------------------------------


def test_resume_between_checkpoint_and_park_leaves_the_job_leasable(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    control = world.ingestion.control

    def inspect_racing_resume(ctx: JobContext) -> None:
        control.pause(context(USER), document_id)
        try:
            ctx.checkpoint()
        except JobStopped:
            control.resume(context(USER), document_id)  # the user resumes before the worker parks the job
            raise

    worker = world.ingestion.worker(owner="w")
    worker.handlers = dict(worker.handlers) | {JobKind.INSPECT: inspect_racing_resume}
    worker.run_once()
    assert world.jobs(document_id) == [("inspect", "queued")]
    world.run()
    assert world.phase(document_id) == "basic_published"


# --- R05 --------------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_publication_commit_holds_the_security_state(request):
    w = postgres_world(request)
    document_id = w.upload(docx_bytes("일반 본문")).document_id
    run_jobs(w, 2)  # inspect, extract (with the document's assessment, 3.13 #51)
    assert w.jobs(document_id)[-1] == ("publish", "queued")
    db = w.stores.db
    with db.transaction():
        w.ingestion.worker(owner="w").run_once()  # the publish transaction joins this one: not yet committed
        assert w.phase(document_id) == "basic_published"
        with (psycopg.connect(request.getfixturevalue("pg_dsn"), autocommit=True) as other,
              pytest.raises(psycopg.errors.LockNotAvailable)):
            other.execute(db.sql("SELECT 1 FROM {security}.states WHERE document_id = %s FOR UPDATE NOWAIT"),
                          (document_id,))


# --- R06 --------------------------------------------------------------------------------------------------


def test_parser_result_of_a_reclaimed_worker_is_not_reused(world):
    world.parser.pages = {1: "Cover", 2: "Quarterly report"}
    document_id = world.upload(pdf_bytes("Cover", ""), name="r.pdf").document_id
    run_jobs(world, 1)  # inspect: the extract job is next (3.13 #51)
    stores, settings = world.stores, world.ingestion.runtime.settings
    record, fence = stores.jobs.claim("old", settings.lease_ttl, {JobKind.EXTRACT})
    parse = world.parser.invoke

    def slow_parse(call, operation):  # the lease expires and another worker takes the job meanwhile
        result = parse(call, operation)
        world.clock.advance(seconds=settings.lease_ttl.total_seconds() + 1)
        assert stores.jobs.claim("other", settings.lease_ttl, {JobKind.EXTRACT})
        return result

    world.parser.invoke = slow_parse
    with pytest.raises(StoreError) as stale:
        extract.run(JobContext(world.ingestion.runtime, record, fence, "old"))
    assert stale.value.code == "STALE_WORKER"
    world.parser.invoke = parse
    world.clock.advance(seconds=settings.lease_ttl.total_seconds() + 1)  # the other worker stopped too
    world.run()
    assert world.phase(document_id) == "basic_published"
    # The stale result is not reused, and the request, recorded as possibly received before it went out, is not
    # sent again: the range is recorded as failed (its text layer is kept).
    assert len(world.parser.calls) == 1
    extract_job = next(job for job in world.stores.jobs.list_for_document(document_id)
                       if job.job.job_kind == JobKind.EXTRACT)
    layout = extract_job.progress["layout"]
    assert layout["results"] == {} and layout["failed"] == ["pages-1-2"]


def test_accepted_control_and_its_event_are_one_transaction(world, monkeypatch):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    documents = world.stores.documents
    record_change = documents.record_change

    def crash_on_accepted(event):
        if event.accepted:
            raise RuntimeError("process died before the event was written")
        return record_change(event)

    monkeypatch.setattr(documents, "record_change", crash_on_accepted)
    with pytest.raises(RuntimeError):
        world.ingestion.control.pause(context(USER), document_id)
    assert documents.get_processing_state(document_id).pause is None  # rolled back with the event
    monkeypatch.undo()
    world.ingestion.control.pause(context(USER), document_id)
    assert [(event.action, event.accepted) for event in change_events(documents, document_id)] == [("pause", True)]


# --- R03-1 ------------------------------------------------------------------------------------------------


def test_parser_missing_an_image_keeps_the_page_unconfirmed(world):
    world.parser.pages = {1: "Quarterly report", 2: "Annex"}  # the parser reports no figure
    world.parser.failed = {3}  # a scanned page the parser fails
    data = with_image(pdf_bytes("Quarterly report", "Annex", ""), 1)
    document_id = world.upload(data, name="r.pdf").document_id
    world.run()
    assert _unconfirmed_pages(world, document_id) == {1, 3}  # the image page stays, the failed page is added


# --- R08 --------------------------------------------------------------------------------------------------


def test_coverage_write_needs_the_job_lease(world):
    world.parser.pages = {1: "Quarterly report, parsed differently"}
    document_id = world.upload(pdf_bytes("Quarterly report"), name="r.pdf").document_id
    run_jobs(world, 1)  # inspect: the extract job is next (3.13 #51)
    stores, settings = world.stores, world.ingestion.runtime.settings
    _, fence = stores.jobs.claim("old", settings.lease_ttl, {JobKind.EXTRACT})
    world.clock.advance(seconds=settings.lease_ttl.total_seconds() + 1)
    assert stores.jobs.claim("other", settings.lease_ttl, {JobKind.EXTRACT})
    before = stores.security.get_state(document_id)
    with pytest.raises(StoreError) as stale:
        world.ingestion.security.set_coverage(document_id, Completeness(state="complete", reasons=[]), fence)
    assert stale.value.code == "STALE_WORKER"
    assert stores.security.get_state(document_id) == before


# --- R09 --------------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_generation_write_waiting_on_the_seal_sees_the_seal(request):
    from tests.support.stores import postgres_stores
    from tests.test_store_model import model, prepared, write_all

    s = postgres_stores(request)
    build = model()
    generation, token = prepared(s)
    write_all(s, build, generation, token)
    extra = model(extra=[{"id": 9, "page": 2, "category": "paragraph", "content": {"html": "", "text": "추가"},
                          "coordinates": [{"x": 0.1, "y": 0.7}, {"x": 0.9, "y": 0.8}]}])
    known = {element.element_id for element in build.elements}
    added = [element for element in extra.elements if element.element_id not in known][:1]
    outcome = {}

    def late_write():
        try:
            s.models.write_generation("d1", generation, fencing_token=token, elements=added)
            outcome["result"] = "written"
        except StoreError as error:
            outcome["result"] = error.code

    with s.db.transaction():
        s.models.seal_generation("d1", generation, token)
        thread = threading.Thread(target=late_write)
        thread.start()
        thread.join(0.5)
        assert thread.is_alive()  # waits for the seal's lease lock
    thread.join(10)
    assert outcome["result"] == "GENERATION_NOT_PREPARING"


# --- R10 --------------------------------------------------------------------------------------------------


def _upload_to(w, collection_id, collections):
    return w.ingestion.upload.register(UploadRequest(
        context=context(USER, collections=collections), file_name="a.docx", stream=io.BytesIO(docx_bytes("본문")),
        collection_id=collection_id))


def test_omitted_collection_uses_the_single_allowed_one(world):
    result = _upload_to(world, None, ("c7",))
    assert world.stores.documents.get_document(result.document_id).document.collection_id == "c7"


@pytest.mark.parametrize(("collection_id", "collections"), [(None, ("c1", "c2")), (None, ()), ("c9", ("c1",))])
def test_ambiguous_or_outside_collection_is_an_invalid_request(world, collection_id, collections):
    with pytest.raises(IngestionError) as error:
        _upload_to(world, collection_id, collections)
    assert error.value.code == "INVALID_REQUEST"


# --- R11 --------------------------------------------------------------------------------------------------


def _failed_document(w) -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "not xml")
    document_id = w.upload(buffer.getvalue(), name="broken.docx").document_id
    w.run()
    assert w.phase(document_id) == "failed"
    return document_id


@pytest.mark.postgres
def test_concurrent_retries_enqueue_one_inspect(request):
    w = postgres_world(request)
    document_id = _failed_document(w)
    refused = []

    def second_retry():
        try:
            w.ingestion.control.retry(context(USER), document_id)
        except IngestionError as error:
            refused.append(error.code)

    with w.stores.db.transaction():
        w.ingestion.control.retry(context(USER), document_id)
        thread = threading.Thread(target=second_retry)
        thread.start()
        thread.join(0.5)
    thread.join(10)
    assert refused == ["CONTROL_NOT_ALLOWED"]
    assert [kind for kind, _ in w.jobs(document_id)].count("inspect") == 2  # the first pass and one retry


# --- worker audit: objects after deletion, enqueue during a pause -----------------------------------------


def test_parser_result_written_after_deletion_is_removed(world):
    world.parser.pages = {2: "Quarterly report"}
    document_id = world.upload(pdf_bytes("Cover", ""), name="r.pdf").document_id
    run_jobs(world, 1)  # inspect: the extract job is next (3.13 #51)
    stores, settings = world.stores, world.ingestion.runtime.settings
    record, fence = stores.jobs.claim("old", settings.lease_ttl, {JobKind.EXTRACT})
    parse = world.parser.invoke
    deleted = threading.Event()

    def parse_while_deleted(call, operation):  # the user deletes and the delete job finishes meanwhile
        world.ingestion.control.cancel(context(USER), document_id)
        world.ingestion.worker(owner="deleter").run_until_idle()
        assert world.phase(document_id) == "deleted"
        deleted.set()
        return parse(call, operation)

    world.parser.invoke = parse_while_deleted
    with pytest.raises((StoreError, JobStopped)):  # the job stops waiting as soon as its lease is revoked
        extract.run(JobContext(world.ingestion.runtime, record, fence, "old"))
    assert deleted.wait(10)  # the call it left behind ends; its result is never written
    assert stores.objects.list_keys(f"documents/{document_id}") == []


@pytest.mark.postgres
def test_job_enqueued_while_a_pause_commits_is_paused(request):
    from indexer.ingestion.scheduler.pipeline import extract_after

    w = postgres_world(request)
    document_id = w.upload(docx_bytes("일반 본문")).document_id
    [inspect_job] = w.stores.jobs.list_for_document(document_id)
    created = {}

    def enqueue():
        created["status"] = w.stores.jobs.enqueue(extract_after(document_id, inspect_job.job_id)).status

    with w.stores.db.transaction():
        w.ingestion.control.pause(context(USER), document_id)
        thread = threading.Thread(target=enqueue)
        thread.start()
        thread.join(0.5)
    thread.join(10)
    assert created["status"] == JobStatus.PAUSED


# --- R12, R13, R11-1 --------------------------------------------------------------------------------------


def test_cancel_of_a_paused_document_still_deletes_it(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.ingestion.control.pause(context(USER), document_id)
    world.ingestion.control.cancel(context(USER), document_id)
    assert world.jobs(document_id)[-1] == ("delete_document", "queued")
    world.run()
    assert world.phase(document_id) == "deleted"
    assert world.stores.objects.list_keys(f"documents/{document_id}") == []


@pytest.mark.postgres
def test_enqueue_takes_the_document_row_before_the_processing_row(request):
    from indexer.ingestion.scheduler.pipeline import extract_after

    w = postgres_world(request)
    document_id = w.upload(docx_bytes("일반 본문")).document_id
    [inspect_job] = w.stores.jobs.list_for_document(document_id)
    db, dsn = w.stores.db, request.getfixturevalue("pg_dsn")
    with psycopg.connect(dsn) as other:  # a control request holding the document row
        other.execute(db.sql("SELECT 1 FROM {documents}.documents WHERE document_id = %s FOR UPDATE"),
                      (document_id,))
        thread = threading.Thread(target=lambda: w.stores.jobs.enqueue(extract_after(document_id, inspect_job.job_id)))
        thread.start()
        thread.join(0.5)
        assert thread.is_alive()
        # the waiting enqueue holds nothing on the processing row, so the request can take it next (no cycle)
        other.execute(db.sql("SELECT 1 FROM {documents}.processing WHERE document_id = %s FOR UPDATE NOWAIT"),
                      (document_id,))
        other.commit()
    thread.join(10)
    assert not thread.is_alive()


def test_exact_transition_does_not_accept_the_target_phase_as_done(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    documents = world.stores.documents
    documents.transition(document_id, "inspecting", expected={"uploaded"})
    documents.transition(document_id, "inspecting", expected={"uploaded"})  # a worker retry: idempotent
    with pytest.raises(StoreError) as error:
        documents.transition(document_id, "inspecting", expected={"uploaded"}, exact=True)
    assert error.value.code == "PHASE_MISMATCH"


# --- progress events: the event lock is the last lock of a transaction ------------------------------------


@pytest.mark.postgres
def test_approval_waiting_for_the_processing_row_holds_no_event_lock(request):
    w = postgres_world(request)
    document_id = w.upload(docx_bytes("기밀 계약 조건")).document_id
    w.run()
    assert w.phase(document_id) == "assessing_security"
    db = w.stores.db
    with psycopg.connect(request.getfixturevalue("pg_dsn")) as worker:  # a worker transition holding the row
        worker.execute(db.sql("SELECT 1 FROM {documents}.processing WHERE document_id = %s FOR UPDATE"),
                       (document_id,))
        thread = threading.Thread(target=lambda: approve(w, document_id))
        thread.start()
        thread.join(0.5)
        assert thread.is_alive()  # the approval's resume waits for the processing row
        # ... without holding the document's event lock, which the worker's own event takes next (no cycle)
        free = worker.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                              (f"document-events:{document_id}",)).fetchone()[0]
        assert free
        worker.rollback()
    thread.join(10)
    assert w.phase(document_id) == "extracting"
    events = [event.event for event in w.stores.documents.list_events(document_id)]
    assert events[-2:] == ["document.security", "document.phase"]  # in the order of the changes


@pytest.mark.parametrize(("failure", "code"), [(psycopg.OperationalError("lost"), "DEPENDENCY_UNAVAILABLE"),
                                              (KeyError("a bug"), "INTERNAL_ERROR")])
def test_1_8_a_job_that_fails_unexpectedly_records_what_failed(world, failure, code):
    def fail(ctx):
        raise failure

    document_id = world.upload(docx_bytes("본문")).document_id
    IngestWorker(world.ingestion.runtime, handlers={JobKind.INSPECT: fail}).run_once()
    [job] = world.stores.jobs.list_for_document(document_id)
    assert job.job.error.code == code and job.job.error.details == {"exception": type(failure).__name__}
    assert job.status == JobStatus.RETRY_WAIT  # the job's own retry, as for any unexpected failure


def test_an_upload_does_not_report_our_own_failure_as_an_invalid_selection(world, monkeypatch):
    def broken(*args, **kwargs):
        raise KeyError("a bug")

    monkeypatch.setattr(upload_module, "validate_selection", broken)
    with pytest.raises(KeyError):
        world.upload(docx_bytes("본문"))


# --- approval wait: exactly while approval blocks a first-pass job (contract 3.1, 3.12) ---------------------------


def _fail_after_judgment(w, monkeypatch, error: BaseException) -> None:
    """The extract job's assessment is committed, then the job ends with `error` instead of finishing."""
    original = w.ingestion.security.assess_document

    def assess_then_fail(document_id, *args, **kwargs):
        original(document_id, *args, **kwargs)
        raise error

    monkeypatch.setattr(w.ingestion.security, "assess_document", assess_then_fail)


@pytest.mark.parametrize(("error", "status"), [(RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "잠시 실패")),
                                                "retry_wait"), (JobStopped(JobStatus.QUEUED), "queued")])
def test_an_extraction_interrupted_after_a_judgment_that_needs_approval_waits_for_it(world, monkeypatch, error,
                                                                                     status):
    _fail_after_judgment(world, monkeypatch, error)
    document_id = world.upload(docx_bytes("기밀 본문")).document_id
    run_jobs(world, 2)  # inspect, extract
    assert ("extract", status) in world.jobs(document_id)
    assert world.phase(document_id) == "assessing_security"
    monkeypatch.undo()
    approve(world, document_id)
    assert world.phase(document_id) == "extracting"
    _run_with_backoff(world)
    assert world.phase(document_id) == "basic_published"


def test_a_lease_lost_after_a_judgment_that_needs_approval_leaves_the_approval_wait(world, monkeypatch):
    class _Killed(BaseException):
        """The worker process dies: nothing of the job is recorded."""

    _fail_after_judgment(world, monkeypatch, _Killed())
    document_id = world.upload(docx_bytes("기밀 본문")).document_id
    worker = world.ingestion.worker(owner="w")
    worker.run_once()
    with pytest.raises(_Killed):
        worker.run_once()
    monkeypatch.undo()
    world.clock.advance(minutes=30)
    world.run()  # the lease is reclaimed; the job waits for the decision
    assert ("extract", "queued") in world.jobs(document_id)
    assert world.phase(document_id) == "assessing_security"


def test_a_rejection_blocking_a_retried_inspection_shows_the_approval_wait(world, monkeypatch):
    document_id = world.upload(docx_bytes("기밀 본문")).document_id
    world.run()
    approve(world, document_id)

    def refuse(ctx):
        raise DocumentFailed(FailureReason.CORRUPTED, make_error("INTERNAL_ERROR", "실패"),
                             UserAction.CONTACT_OPERATOR)

    IngestWorker(world.ingestion.runtime, handlers={JobKind.PUBLISH: refuse}).run_once()
    assert world.phase(document_id) == "failed"
    world.ingestion.control.retry(context(USER), document_id)
    approve(world, document_id, "rejected")
    assert world.phase(document_id) == "assessing_security"
    world.run()
    assert ("inspect", "queued") in world.jobs(document_id)
    approve(world, document_id)
    assert world.phase(document_id) == "inspecting"
    world.run()
    assert world.phase(document_id) == "basic_published"


def test_a_held_extraction_whose_judgment_needs_approval_is_held_for_review(world, monkeypatch):
    monkeypatch.setattr(extract, "evaluate", lambda *args: SimpleNamespace(
        held=True, warnings=[], missing_unit_ratio=1.0, failed_region_ratio=0.0, source_text_recall=None))
    document_id = world.upload(docx_bytes("기밀 본문")).document_id
    world.run()
    assert world.stores.security.get_state(document_id).approval_state == ApprovalState.PENDING
    assert world.phase(document_id) == "held_for_review" and ("extract", "succeeded") in world.jobs(document_id)


@pytest.mark.postgres
def test_the_end_of_a_job_takes_the_processing_row_exclusively_before_it_shares_it(request, monkeypatch):
    """Sharing the row (`enqueue`) and upgrading later deadlocks two transactions that both did so. The extraction's
    end changes no phase before it enqueues the publication."""
    w = postgres_world(request)
    document_id = w.upload(docx_bytes("일반 본문")).document_id
    db, dsn = w.stores.db, request.getfixturevalue("pg_dsn")
    IngestWorker(w.ingestion.runtime, kinds={JobKind.INSPECT}).run_once()
    original, outcome, threads, waited = w.stores.jobs.enqueue, [], [], []

    def other_holder():
        with psycopg.connect(dsn) as other:
            try:
                for lock in ("SHARE", "UPDATE"):
                    other.execute(db.sql(f"SELECT 1 FROM {{documents}}.processing FOR {lock}"))
                outcome.append("ok")
            except psycopg.errors.DeadlockDetected:
                outcome.append("deadlock")

    def enqueue_then_contend(new):
        record = original(new)
        threads.append(threading.Thread(target=other_holder))
        with lock_watch(db) as waited_for:
            threads[-1].start()
            waited.append(waited_for(threads[-1]))  # the other holder now waits for this transaction
        return record

    monkeypatch.setattr(w.stores.jobs, "enqueue", enqueue_then_contend)
    IngestWorker(w.ingestion.runtime, kinds={JobKind.EXTRACT}).run_once()
    threads[0].join(10)
    assert waited == [True] and outcome == ["ok"]
    assert w.jobs(document_id) == [("inspect", "succeeded"), ("extract", "succeeded"), ("publish", "queued")]


# --- row lock order: document -> processing -> security state -> job rows -------------------------------------------


@pytest.mark.postgres
def test_a_publication_and_an_assessment_record_do_not_deadlock(request, monkeypatch):
    w = postgres_world(request)
    document_id = w.upload(docx_bytes("일반 본문")).document_id
    w.run(without=(JobKind.PUBLISH,))
    latest = w.stores.security.list_assessments(document_id)[-1]
    another = latest.model_copy(update={"assessment_id": new_uuid7()})
    lease = w.stores.security.assessment_leases.acquire((document_id, lease_key_of(latest)), "other", SETTINGS.lease_ttl)
    errors: list[BaseException] = []

    def record() -> None:
        try:
            w.ingestion.security.record(another, fencing_token=lease.fencing_token)
        except Exception as error:  # noqa: BLE001 - reported by the assertion below
            errors.append(error)

    thread = threading.Thread(target=record)
    set_language = w.stores.documents.set_language

    def record_meanwhile(*args):
        # the publication holds the processing row and is about to write the document row
        with lock_watch(w.stores.db) as waited_for:
            thread.start()
            waited_for(thread)
        return set_language(*args)

    monkeypatch.setattr(w.stores.documents, "set_language", record_meanwhile)
    w.run()
    thread.join(10)
    assert not thread.is_alive() and errors == []
    [publish] = [job for job in w.stores.jobs.list_for_document(document_id) if job.job.job_kind == JobKind.PUBLISH]
    assert publish.status == JobStatus.SUCCEEDED and publish.job.attempt_count == 1
    assert w.stores.security.list_assessments(document_id)[-1].assessment_id == another.assessment_id


@pytest.mark.postgres
def test_requeueing_an_expired_lease_and_claiming_it_never_waits_for_the_document_row(request):
    w = postgres_world(request)
    document_id = w.upload(docx_bytes("일반 본문")).document_id
    assert w.stores.jobs.claim("lost-worker", SETTINGS.lease_ttl) is not None
    w.clock.advance(seconds=SETTINGS.lease_ttl.total_seconds() * 2)
    db = w.stores.db
    claimed, errors = [], []

    def claim() -> None:
        try:
            claimed.append(w.stores.jobs.claim("next-worker", SETTINGS.lease_ttl))
        except Exception as error:  # noqa: BLE001 - reported by the assertion below
            errors.append(error)

    thread = threading.Thread(target=claim)
    with psycopg.connect(request.getfixturevalue("pg_dsn")) as control:  # a control request: document, then jobs
        control.execute(db.sql("SELECT 1 FROM {documents}.documents WHERE document_id = %s FOR UPDATE"),
                        (document_id,))
        with lock_watch(db) as waited_for:
            thread.start()
            waited_for(thread)
        control.execute(db.sql("UPDATE {jobs}.jobs SET updated_at = updated_at WHERE document_id = %s"),
                        (document_id,))
        control.commit()
    thread.join(10)
    assert not thread.is_alive() and errors == []
    assert claimed[0] is not None


@pytest.mark.postgres
def test_lock_for_change_takes_every_row_that_comes_before_the_jobs(request):
    w = postgres_world(request)
    document_id = w.upload(docx_bytes("일반 본문")).document_id
    db = w.stores.db
    with db.transaction():
        w.stores.documents.lock_for_change(document_id)
        for table in ("{documents}.documents", "{documents}.processing", "{security}.states"):
            with psycopg.connect(request.getfixturevalue("pg_dsn")) as other, \
                    pytest.raises(psycopg.errors.LockNotAvailable):
                other.execute(db.sql(f"SELECT 1 FROM {table} WHERE document_id = %s FOR SHARE NOWAIT"),
                              (document_id,))
