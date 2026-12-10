"""Group 1 I-03·I-05·I-06·I-09·I-10(basic)·I-11 end to end: upload → inspect → extract (with the document's
security assessment, 3.13 #51 `document` mode) → publish on memory and PostgreSQL stores, with a fake assessor and
a fake layout parser (no real providers). The element-level `content` mode (inspect → assess → extract → publish)
keeps one case here.

Appendix A cases: 1 (User `sensitive` → held before publication; Admin → published), 7 (held documents accept only
`cancel`), 37 (pause/resume reuses finished work), 38 (late results after cancel are rejected).
"""
import io
import logging
import zipfile

import pytest
from indexer.contract.ingestion import ApprovalState
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.publication import PublicationStatus
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.failures import JobStopped
from indexer.ingestion.upload import UploadRequest
from indexer.ingestion.workers import inspect
from indexer.ingestion.workers.context import JobContext
from indexer.store.errors import StoreError

from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    ADMIN,
    OTHER,
    USER,
    content_world,
    context,
    docx_bytes,
    memory_world,
    pdf_bytes,
    postgres_world,
)

world = implementations(memory=memory_world, postgres=postgres_world)
content = implementations(memory=content_world(memory_world), postgres=content_world(postgres_world))
PIPELINE = [("inspect", "succeeded"), ("extract", "succeeded"), ("publish", "succeeded")]
CONTENT_PIPELINE = [("inspect", "succeeded"), ("assess_security", "succeeded"), ("extract", "succeeded"),
                    ("publish", "succeeded")]


def approve(w, document_id, decision="approved"):
    state = w.stores.security.get_state(document_id)
    return w.ingestion.security.decide(context(ADMIN), document_id, state.approval_basis_assessment_ids,
                                       state.state_version, decision, "checked")


def test_general_upload_is_published_and_searchable_state_is_set(world):
    result = world.upload(docx_bytes("일반 본문입니다.", table=[["항목", "값"], ["a", "1"]]))
    assert world.phase(result.document_id) == "uploaded" and world.jobs(result.document_id) == [("inspect", "queued")]
    assert world.run() == 3
    document_id = result.document_id
    assert world.phase(document_id) == "basic_published" and world.jobs(document_id) == PIPELINE
    security = world.stores.security.get_state(document_id)
    assert security.approval_state == ApprovalState.NOT_REQUIRED and security.classification == "general"
    assert security.assessment_coverage.state == "complete"
    state = world.stores.publication.generation_state(document_id)
    assert state.active_generation == 1 and state.latest_generation == 1
    assert world.stores.models.generation_state(document_id) == state
    [manifest] = world.stores.publication.list_for_document(document_id)
    assert manifest.status == PublicationStatus.ACTIVE and manifest.base_generation is None
    assert [(channel.channel.value, channel.state) for channel in manifest.channels] == [("lexical", "ready")]
    assert manifest.representation_count == manifest.channels[0].item_count > 0
    assert manifest.components.capabilities and not manifest.components.lineage
    elements = world.stores.models.list_elements(document_id, 1).items
    assert {element.element_type for element in elements} >= {"section", "text", "table"}
    units = world.stores.documents.list_source_units(document_id)
    assert [unit.unit_kind for unit in units] == ["whole_file"]
    # the document was judged once, as one document version, and an original format needs no parser
    assert len(world.assessor.calls) == 1 and world.parser.calls == []
    [record] = world.stores.security.list_assessments(document_id)
    assert record.mode == "document" and record.target.generation == 1
    view = world.ingestion.control.status(context(USER), document_id)
    assert view.phase == "basic_published" and view.searchable and view.approval_state == "not_required"


def test_case_1_sensitive_user_upload_waits_for_approval_before_publication(world):
    """3.13 #51: the document is extracted and judged; a result that needs approval holds its publication."""
    document_id = world.upload(docx_bytes("기밀 계약 조건")).document_id
    world.run()
    assert world.phase(document_id) == "assessing_security"
    assert world.jobs(document_id) == [*PIPELINE[:2], ("publish", "queued")]  # not leased before the decision
    assert world.stores.security.get_state(document_id).approval_state == ApprovalState.PENDING
    assert world.stores.publication.generation_state(document_id).active_generation is None
    view = world.ingestion.control.status(context(USER), document_id)
    assert view.approval_state == "pending" and not view.searchable
    approve(world, document_id)  # Admin approval lets the waiting publication run
    world.run()
    assert world.phase(document_id) == "basic_published" and world.jobs(document_id) == PIPELINE
    assert len(world.assessor.calls) == 1  # the assessment was not repeated


def test_case_1_content_mode_waits_for_approval_without_extract(content):
    """The element-level mode assesses the locally read content first: no extract before the decision (3.13)."""
    document_id = content.upload(docx_bytes("기밀 계약 조건")).document_id
    content.run()
    assert content.phase(document_id) == "assessing_security"
    assert content.jobs(document_id) == CONTENT_PIPELINE[:2]
    approve(content, document_id)  # Admin approval resumes at the stopped step
    assert content.phase(document_id) == "extracting" and content.jobs(document_id)[-1] == ("extract", "queued")
    content.run()
    assert content.phase(document_id) == "basic_published" and content.jobs(document_id) == CONTENT_PIPELINE
    assert len(content.assessor.calls) == 1  # the assessment was not repeated


def test_case_1_admin_upload_of_sensitive_content_needs_no_approval(world):
    document_id = world.upload(docx_bytes("기밀 계약 조건"), actor=ADMIN).document_id
    world.run()
    security = world.stores.security.get_state(document_id)
    assert security.classification == "sensitive" and security.approval_state == ApprovalState.NOT_REQUIRED
    assert world.phase(document_id) == "basic_published"


def test_rejected_document_is_not_processed_and_only_cancel_is_accepted(world):
    document_id = world.upload(docx_bytes("기밀 계약 조건")).document_id
    world.run()
    approve(world, document_id, "rejected")
    assert world.run() == 0 and world.jobs(document_id) == [*PIPELINE[:2], ("publish", "queued")]
    control = world.ingestion.control
    for action in (control.pause, control.resume, control.retry):  # case 7
        with pytest.raises(IngestionError) as error:
            action(context(USER), document_id)
        assert error.value.code == "SECURITY_APPROVAL_REQUIRED"
    control.cancel(context(USER), document_id)
    world.run()
    assert world.phase(document_id) == "deleted"
    events = world.stores.documents.list_changes(document_id)
    assert [(event.action, event.accepted) for event in events] == [
        ("pause", False), ("resume", False), ("retry", False), ("cancel", True)]


def test_pdf_goes_through_the_layout_route_and_unreadable_pages_stay_unassessed(world):
    world.parser.pages = {1: "Quarterly report", 2: "scanned text"}
    document_id = world.upload(pdf_bytes("Quarterly report", ""), name="r.pdf").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    coverage = world.stores.security.get_state(document_id).assessment_coverage
    assert coverage.state == "partial" and len(coverage.unconfirmed_ranges) == 1  # page 2 has no text layer
    assert len(world.parser.calls) == 1 and world.parser.calls[0].task_type == "layout_analysis"
    texts = [element.text for element in world.stores.models.list_elements(document_id, 1).items]
    assert "scanned text" in texts


def test_nothing_readable_is_a_failed_assessment_that_needs_approval(world):
    """Neither the text layer nor the parser reads anything: the judgment fails without a model call and the
    document waits for approval whoever uploaded it (3.13); the quality gate holds it too."""
    document_id = world.upload(pdf_bytes(""), name="scan.pdf", actor=ADMIN).document_id
    world.run()
    security = world.stores.security.get_state(document_id)
    assert security.assessment_state == "failed" and security.approval_state == ApprovalState.PENDING
    assert world.assessor.calls == []  # nothing was sent to the model
    [record] = world.stores.security.list_assessments(document_id)
    assert record.error.code == "SECURITY_CONTENT_UNAVAILABLE"


def test_quality_gate_holds_a_document_with_missing_pages(world):
    world.parser.pages, world.parser.failed = {1: "first page"}, {2, 3}  # scanned pages the parser fails
    document_id = world.upload(pdf_bytes("first page", "", ""), name="q.pdf").document_id
    world.run()
    assert world.phase(document_id) == "held_for_review"
    state = world.stores.documents.get_processing_state(document_id)
    assert state.quality_warnings and "3개 중 2개" in state.quality_warnings[0]
    assert [kind for kind, _ in world.jobs(document_id)] == ["inspect", "extract"]
    assert world.stores.publication.generation_state(document_id).active_generation is None


def test_case_37_pause_stops_new_leases_and_resume_reuses_finished_jobs(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    worker = world.ingestion.worker(owner="w")
    worker.run_once()  # inspect
    world.ingestion.control.pause(context(USER), document_id)
    assert world.jobs(document_id) == [("inspect", "succeeded"), ("extract", "paused")]
    assert world.run() == 0
    view = world.ingestion.control.resume(context(USER), document_id)
    assert not view.paused
    world.run()
    assert world.jobs(document_id) == PIPELINE and len(world.assessor.calls) == 1
    with pytest.raises(IngestionError) as error:
        world.ingestion.control.resume(context(USER), document_id)  # nothing paused
    assert error.value.code == "CONTROL_NOT_ALLOWED"


def test_running_job_parks_at_its_checkpoint_when_the_document_is_paused(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    record, fence = world.stores.jobs.claim("w", world.ingestion.runtime.settings.lease_ttl)
    world.ingestion.control.pause(context(USER), document_id)
    worker = world.ingestion.worker(owner="w")
    with pytest.raises(JobStopped) as stopped:
        inspect.run(JobContext(world.ingestion.runtime, record, fence, "w"))
    assert stopped.value.status == JobStatus.PAUSED
    world.stores.jobs.park(fence, JobStatus.PAUSED)
    world.ingestion.control.resume(context(USER), document_id)
    worker.run_until_idle()
    assert world.phase(document_id) == "basic_published"


def test_case_38_cancel_deletes_and_late_results_are_rejected(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.ingestion.worker(owner="w").run_once()  # inspect
    record, fence = world.stores.jobs.claim("late-worker", world.ingestion.runtime.settings.lease_ttl)
    assert record.job.job_kind == JobKind.EXTRACT
    world.ingestion.control.cancel(context(USER), document_id)
    assert world.phase(document_id) == "deleting"
    with pytest.raises(StoreError) as error:  # the cancelled worker finishes late
        JobContext(world.ingestion.runtime, record, fence, "late-worker").finish({"late": True})
    assert error.value.code == "STALE_WORKER"
    world.run()
    assert world.phase(document_id) == "deleted"
    assert world.stores.objects.list_keys(f"documents/{document_id}") == []
    assert world.stores.publication.generation_state(document_id).deleted_at is not None
    statuses = dict(world.jobs(document_id))
    assert statuses["extract"] == "cancelled" and statuses["delete_document"] == "succeeded"
    with pytest.raises(IngestionError) as error:  # deleted: not visible any more
        world.ingestion.control.status(context(USER), document_id)
    assert error.value.code == "DOCUMENT_NOT_FOUND"


def test_cancel_after_publication_hides_the_document(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.run()
    world.ingestion.control.cancel(context(USER), document_id)
    world.run()
    assert world.phase(document_id) == "deleted"
    with pytest.raises(StoreError) as error:  # no new content for a deleted document
        world.stores.models.issue_generation(document_id)
    assert error.value.code == "DOCUMENT_NOT_FOUND"


def test_failed_document_can_be_retried(world, caplog):
    broken = docx_bytes("본문").replace(b"word/document.xml", b"word/documenX.xml")
    with pytest.raises(IngestionError):  # the package marker is checked at upload
        world.upload(broken)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "not xml")
    document_id = world.upload(buffer.getvalue(), name="broken.docx").document_id
    with caplog.at_level(logging.INFO, logger="indexer.ingestion.worker"):
        world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and state.failure.reason == "corrupted"
    # The worker log names the failed job, its document and the error code.
    failed = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any(document_id in message and "reason=corrupted" in message
               and f"code={state.failure.error.code}" in message for message in failed)
    view = world.ingestion.control.status(context(USER), document_id)
    assert view.failure.user_action == "convert_format"
    with pytest.raises(IngestionError) as error:
        world.ingestion.control.pause(context(USER), document_id)
    assert error.value.code == "CONTROL_NOT_ALLOWED"
    world.ingestion.control.retry(context(USER), document_id)
    assert world.phase(document_id) == "inspecting"
    world.run()
    assert world.phase(document_id) == "failed"
    assert [kind for kind, _ in world.jobs(document_id)].count("inspect") == 2


def test_a_parser_refusal_keeps_its_code_and_message(world, monkeypatch, caplog):
    """A leaf reader's or parser's `IndexerError` reaches the job and the document with its own code and message
    (e.g. a parser's HTTP 401), not as `INTERNAL_ERROR`."""
    from indexer.contracts import IndexerError
    from indexer.ingestion.scheduler import runner

    def refuse(ctx):
        raise IndexerError("PARSER_HTTP_ERROR", "파서 서버가 요청을 거부했습니다 (HTTP 401).", 401)

    monkeypatch.setitem(runner.HANDLERS, JobKind.EXTRACT, refuse)
    document_id = world.upload(docx_bytes("본문")).document_id
    with caplog.at_level(logging.INFO, logger="indexer.ingestion.worker"):
        world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and state.failure.error.code == "PARSER_HTTP_ERROR"
    assert state.failure.reason == "provider_unavailable" and "401" in state.failure.error.message
    assert any("code=PARSER_HTTP_ERROR" in record.getMessage() for record in caplog.records)


def test_duplicate_upload_is_limited_to_visible_documents(world):
    data = docx_bytes("같은 파일")
    first = world.upload(data).document_id
    with pytest.raises(IngestionError) as error:
        world.upload(data)
    assert error.value.code == "DUPLICATE_DOCUMENT" and error.value.error.details["document_ids"] == first
    other = world.upload(data, actor=OTHER)  # another user cannot see the first: a normal new upload
    assert other.document_id != first
    with pytest.raises(IngestionError) as error:  # Admin sees both through the progress-status path
        world.upload(data, actor=ADMIN)
    assert set(error.value.error.details["document_ids"].split(",")) == {first, other.document_id}
    again = world.upload(data, allow_duplicate=True)
    assert again.document_id not in (first, other.document_id)
    world.ingestion.control.cancel(context(USER), first)
    with pytest.raises(IngestionError) as error:  # deleting documents are not duplicates
        world.upload(data)
    assert error.value.error.details["document_ids"] == again.document_id


def test_upload_checks_collection_scope_size_and_format(world):
    with pytest.raises(IngestionError) as error:
        world.ingestion.upload.register(UploadRequest(context=context(USER, collections=("c9",)), file_name="a.txt",
                                                      stream=io.BytesIO(b"x"), collection_id="c1"))
    assert error.value.code == "INVALID_REQUEST"
    for data, name, code in ((b"%PDF-1.4", "a.docx", "INVALID_FORMAT"), (b"", "a.txt", "INVALID_FORMAT"),
                             (b"x", "a.exe", "INVALID_FORMAT"), (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "a.doc",
                                                                 "INVALID_FORMAT")):
        with pytest.raises(IngestionError) as error:
            world.upload(data, name=name)
        assert error.value.code == code
    assert world.stores.objects.list_keys("documents") == []  # nothing stored for refused uploads


def test_plain_text_and_markdown_are_published(world):
    document_id = world.upload("# 제목\n\n첫 문단\n\n둘째 문단".encode(), name="note.md").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    texts = [element.text for element in world.stores.models.list_elements(document_id, 1).items]
    assert "첫 문단" in texts and "둘째 문단" in texts
