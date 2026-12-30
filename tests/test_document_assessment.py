"""#51: the security assessment decides a document's classification for approval and access (contract 3.13).

- `document` (the default mode): the document version is judged once after its extraction and before its
  publication, in the overview's content units, their results combined by rule; unassessed ranges never hold it;
  questions never call the model; the same source reuses its judgment and approval.
- `disabled`: a document without any assessment gets a skipped record and is processed without approval; an
  assessed document keeps its state; turning the assessment on again judges the skipped documents.
"""
import io

import pytest
from indexer.config import Config
from indexer.contract.ingestion import ApprovalState

from apps.api.main import create_app
from tests.support.api import Api, signed_in
from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    ADMIN,
    USER,
    context,
    docx_bytes,
    memory_world,
    postgres_world,
    use_mode,
    with_image,
)
from tests.support.store_data import USER as STORE_USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_security_service import FakeGateway, item, register, service

world = implementations(memory=memory_world, postgres=postgres_world)
stores = implementations(memory=memory_stores, postgres=postgres_stores)


def approve(w, document_id, decision="approved"):
    state = w.stores.security.get_state(document_id)
    return w.ingestion.security.decide(context(ADMIN), document_id, state.approval_basis_assessment_ids,
                                       state.state_version, decision, "checked")


def _records(w, document_id):
    return w.stores.security.list_assessments(document_id)


# --- the document mode ------------------------------------------------------------------------------------------

def test_a_document_is_judged_once_as_one_version_after_its_extraction(world):
    document_id = world.upload(docx_bytes("일반 본문입니다.", table=[["항목", "값"], ["a", "1"]])).document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    [record] = _records(world, document_id)
    document = world.stores.documents.get_document(document_id).document
    assert (record.mode, record.trigger, record.target.generation) == ("document", "upload", 1)
    assert record.target.source_sha256 == document.file.sha256
    assert record.target.items and all(target.subject.kind == "content_unit" for target in record.target.items)
    [request] = world.assessor.calls
    assert len(request.items) == len(record.target.items)
    state = world.stores.security.get_state(document_id)
    assert state.classification == "general" and state.approval_state == ApprovalState.NOT_REQUIRED


def test_a_section_is_judged_together(world):
    """The overview's unit: the paragraphs of one section go to the model as one item."""
    data = docx_bytes("첫 문단의 내용입니다. " * 20, "둘째 문단의 내용입니다. " * 20)
    document_id = world.upload(data).document_id
    world.run()
    [request] = world.assessor.calls
    texts = [str(unit.content.get("text")) for unit in request.items]
    assert any("첫 문단" in text and "둘째 문단" in text for text in texts)
    assert world.phase(document_id) == "basic_published"


def test_headings_without_content_are_judged_too(world):
    """Text the overview leaves out (a heading with nothing under it) is content as well."""
    document_id = world.upload(docx_bytes()).document_id  # only the title heading
    world.run()
    [record] = _records(world, document_id)
    assert record.execution_status == "succeeded" and record.target.items


def test_unassessed_ranges_never_hold_a_document(world):
    """Pictures are not judged: the coverage says so, the approval does not wait for it (3.13 #51)."""
    from docx import Document
    from PIL import Image

    image = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(image, format="PNG")
    book = Document()
    book.add_paragraph("본문")
    book.add_paragraph().add_run().add_picture(io.BytesIO(image.getvalue()))
    data = io.BytesIO()
    book.save(data)
    document_id = world.upload(data.getvalue(), name="image.docx").document_id
    world.run()
    state = world.stores.security.get_state(document_id)
    assert state.assessment_coverage.state == "partial" and state.approval_state == ApprovalState.NOT_REQUIRED
    assert world.phase(document_id) == "basic_published"


def test_a_scanned_page_is_parsed_before_any_approval(world):
    """The assessment and the external transfer policy are separate: the parser reads before the judgment."""
    world.parser.pages = {2: "scanned annex"}
    from tests.support.ingestion import pdf_bytes

    world.upload(with_image(pdf_bytes("Cover", ""), 1), name="scan.pdf")
    world.run()
    assert world.parser.calls  # read before anything was decided
    [request] = world.assessor.calls
    assert any("scanned annex" in str(unit.content) for unit in request.items)


def test_a_sensitive_user_upload_waits_before_its_publication_and_the_approval_covers_the_source(world):
    document_id = world.upload(docx_bytes("기밀 계약 조건")).document_id
    world.run()
    assert world.phase(document_id) == "assessing_security"
    assert world.stores.publication.generation_state(document_id).active_generation is None
    assert world.jobs(document_id)[-1] == ("publish", "queued")
    approve(world, document_id)
    assert world.phase(document_id) == "extracting"
    world.run()
    assert world.phase(document_id) == "basic_published"
    calls = len(world.assessor.calls)
    # the same source extracted again: its judgment and approval stand, no model call, no new approval
    result = world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    assert result["accepted"]
    world.run()
    assert len(world.assessor.calls) == calls and len(_records(world, document_id)) == 1
    assert world.stores.security.get_state(document_id).approval_state == ApprovalState.APPROVED
    assert world.stores.publication.generation_state(document_id).active_generation == 2


def test_a_reading_that_changes_what_is_sent_is_judged_again(world):
    """The same file read another way: judged again when the content sent differs, not when nothing changes."""
    data = "부서;금액\r\n영업;10\r\n".encode()
    document_id = world.upload(data, name="d.csv", source_reading={"delimiter": ";"}).document_id
    world.run()
    calls = len(world.assessor.calls)
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")  # nothing changes
    world.run()
    assert len(world.assessor.calls) == calls and len(_records(world, document_id)) == 1
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                      source_reading={"header": "first_row"})
    world.run()
    assert len(world.assessor.calls) == calls + 1
    first, second = _records(world, document_id)
    assert first.target.source_sha256 == second.target.source_sha256  # the same file
    assert first.target.input_hash != second.target.input_hash


def test_returning_to_an_earlier_reading_is_judged_again_so_the_state_follows_the_reading_in_force(world):
    """A → B → A: the record of the first A is not the state's basis (B's record is the latest): reusing it would
    answer with B's state."""
    data = "부서;금액\r\n영업;10\r\n".encode()
    document_id = world.upload(data, name="d.csv", source_reading={"delimiter": ";"}).document_id
    world.run()
    for change in ({"header": "first_row"}, {"header": "auto"}):
        world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", source_reading=change)
        world.run()
    records = _records(world, document_id)
    assert len(records) == 3 and len(world.assessor.calls) == 3
    assert records[0].target.input_hash == records[2].target.input_hash != records[1].target.input_hash
    assert world.stores.security.get_state(document_id).latest_assessment_id == records[2].assessment_id


def test_a_reprocess_the_quality_gate_does_not_publish_is_not_assessed(world, monkeypatch):
    """What is never published does not change the security state the published generation is under."""
    import dataclasses

    from indexer.ingestion.workers import extract
    document_id = world.upload("부서;금액\r\n영업;10\r\n".encode(), name="d.csv",
                               source_reading={"delimiter": ";"}).document_id
    world.run()
    real, calls = extract.evaluate, len(world.assessor.calls)
    monkeypatch.setattr(extract, "evaluate", lambda *args: dataclasses.replace(real(*args), held=True))
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                      source_reading={"header": "first_row"})
    world.run()
    assert len(world.assessor.calls) == calls and len(_records(world, document_id)) == 1
    assert world.stores.publication.generation_state(document_id).active_generation == 1
    from indexer.contract.documents import SourceReading
    assert world.stores.documents.get_document(document_id).document.source_reading == SourceReading(delimiter=";")


def test_a_reprocess_that_is_not_published_leaves_the_coverage_of_the_served_generation(world, monkeypatch):
    """The coverage is the generation's: a reprocess's becomes the state's when its generation is published."""
    from indexer.contract.jobs import JobKind
    from indexer.office_inspection import SheetLimits
    data = "\r\n".join(f"{index};{index * 2}" for index in range(120)).encode() + b"\r\n"
    document_id = world.upload(data, name="d.csv", source_reading={"delimiter": ";"}).document_id
    world.run()
    served = world.stores.security.get_state(document_id).assessment_coverage
    monkeypatch.setattr("indexer.office_inspection.NATIVE_SHEET_LIMITS",
                        SheetLimits(rows=50, columns=100, cells=2000, cell_elements=100_000))
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                      source_reading={"header": "first_row"})
    world.run(without=(JobKind.PUBLISH,))  # the publication does not happen
    assert world.jobs(document_id)[-1] == ("publish", "queued")
    assert len(_records(world, document_id)) == 2  # the reprocess was judged ...
    assert world.stores.security.get_state(document_id).assessment_coverage == served  # ... the served one stands


def test_a_reprocess_judgment_relaxes_the_classification_only_when_its_generation_is_published(world, monkeypatch,
                                                                                                tmp_path):
    from indexer.contract.jobs import JobKind
    from indexer.ingestion.routes import local
    from indexer.ingestion.workers import local_reading
    # an approver's own documents: sensitive without a decision, so they can be judged again (3.13 결합 3)
    document_id = world.upload(docx_bytes("기밀 계약 조건"), actor=ADMIN).document_id
    world.run()
    other = world.upload(docx_bytes("기밀 별도 조건"), actor=ADMIN).document_id  # its generation is published
    world.run()
    assert world.stores.security.get_state(document_id).classification == "sensitive"
    general = tmp_path / "general.docx"
    general.write_bytes(docx_bytes("일반 본문"))
    monkeypatch.setattr(local_reading, "read_local", lambda path, fmt, reading=None: local.read_local(general, fmt))
    world.ingestion.control.reprocess(context(ADMIN), document_id, reason="user_request", from_step="assess_security")
    world.run(without=(JobKind.PUBLISH,))  # the publication does not happen
    assert world.jobs(document_id)[-1] == ("publish", "queued")
    # judged general, not served: the served generation stays under what it was
    assert [r.classification for r in _records(world, document_id)] == ["sensitive", "general"]
    assert world.stores.security.get_state(document_id).classification == "sensitive"
    world.ingestion.control.reprocess(context(ADMIN), other, reason="user_request", from_step="assess_security")
    world.run()
    assert world.stores.security.get_state(other).classification == "general"


def test_a_final_failure_of_a_reprocess_judgment_is_undetermined_when_its_generation_is_published(world, monkeypatch):
    """The classification a publication applies follows `effective_classification`: a final failure is
    `undetermined`, not `sensitive` as the served generation was and not left out."""
    from indexer.contract.errors import make_error
    from indexer.security import AssessorReply
    document_id = world.upload(docx_bytes("기밀 계약 조건"), actor=ADMIN).document_id
    world.run()
    assert world.stores.security.get_state(document_id).classification == "sensitive"
    monkeypatch.setattr(type(world.assessor), "__call__",
                        lambda self, request: AssessorReply(status="failed",
                                                            error=make_error("INVALID_REQUEST", "no")))
    world.ingestion.control.reprocess(context(ADMIN), document_id, reason="user_request", from_step="assess_security")
    world.run()
    state = world.stores.security.get_state(document_id)
    assert state.approval_state == ApprovalState.PENDING and _records(world, document_id)[-1].execution_status == "failed"
    approve(world, document_id)
    world.run()
    assert world.stores.security.get_state(document_id).classification == "undetermined"


def test_an_explicit_reassessment_judges_the_same_source_again(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.run()
    calls = len(world.assessor.calls)
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", from_step="assess_security")
    world.run()
    assert len(world.assessor.calls) == calls + 1
    first, second = _records(world, document_id)
    assert (first.trigger, second.trigger) == ("upload", "reprocess") and second.target.generation == 2


def test_questions_never_assess_in_the_document_mode(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.run()
    calls = len(world.assessor.calls)
    assert world.ingestion.security.provisionable(document_id) and len(world.assessor.calls) == calls
    assert world.ingestion.security.mode() == "document"


# --- the document's result from its units --------------------------------------------------------------------------

def _complete(judged):
    from indexer.contract.values import Completeness

    return Completeness(state="complete", reasons=[])


def _units(*texts):
    return [item(f"u{index}", text) for index, text in enumerate(texts, 1)]


def _judge(stores, reply_of_units, *texts):
    from indexer.security import AssessorReply

    register(stores)
    gateway = FakeGateway(AssessorReply(status="output", **reply_of_units))
    outcome = service(stores, gateway).assess_document(
        "d1", _units(*texts), trigger="upload", requested_by=STORE_USER, generation=1,
        coverage=_complete)
    return outcome, stores.security.list_assessments("d1")


def test_any_sensitive_unit_makes_the_document_sensitive(stores):
    from indexer.contract.errors import make_error

    outcome, [record] = _judge(stores, {
        "output": {"classification": "sensitive", "confidence": 0.9, "findings": [
            {"category": "c", "reason": "r", "item_indexes": [1]}],
            "items": [{"index": 1, "classification": "sensitive", "confidence": 0.9}]},
        "failures": {0: make_error("DEPENDENCY_UNAVAILABLE", "down")}}, "가", "나")
    assert outcome.status == "assessed" and record.classification == "sensitive"
    assert [location.source_unit_id for finding in record.findings for location in finding.source_locations] == \
        ["u2"]


def test_a_unit_without_a_result_fails_the_document_unless_one_is_sensitive(stores):
    from indexer.contract.errors import make_error

    outcome, [record] = _judge(stores, {
        "output": {"classification": "general", "confidence": 0.9, "findings": [],
                   "items": [{"index": 1, "classification": "general", "confidence": 0.9}]},
        "failures": {0: make_error("SECURITY_INPUT_TOO_LARGE", "big", category="limit_exceeded")}}, "가", "나")
    assert record.execution_status == "failed" and record.error.code == "SECURITY_INPUT_TOO_LARGE"
    assert outcome.state.approval_state == ApprovalState.PENDING


def test_the_most_restrictive_unit_result_is_the_documents(stores):
    outcome, [record] = _judge(stores, {"output": {
        "classification": "undetermined", "confidence": 0.5, "findings": [],
        "items": [{"index": 0, "classification": "general", "confidence": 0.9},
                  {"index": 1, "classification": "undetermined", "confidence": 0.5}]}}, "가", "나")
    assert record.classification == "undetermined" and record.provenance.confidence == 0.5
    assert outcome.state.approval_state == ApprovalState.PENDING


def test_one_caller_judges_a_document_version_at_a_time(stores):
    from datetime import timedelta

    from indexer.store.security.interface import document_lease_key

    register(stores)
    sha = stores.documents.get_document("d1").document.file.sha256
    stores.security.assessment_leases.acquire(("d1", document_lease_key(sha)), "other", timedelta(minutes=5))
    gateway = FakeGateway()
    outcome = service(stores, gateway).assess_document(
        "d1", _units("가"), trigger="upload", requested_by=STORE_USER, generation=1,
        coverage=_complete)
    assert outcome.status == "incomplete" and gateway.calls == []


# --- the disabled mode ---------------------------------------------------------------------------------------------

def test_disabled_records_a_skip_and_processes_without_approval(world):
    use_mode(world.stores, "disabled")
    document_id = world.upload(docx_bytes("기밀 계약 조건")).document_id
    world.run()
    assert world.assessor.calls == [] and world.phase(document_id) == "basic_published"
    [record] = _records(world, document_id)
    assert (record.mode, record.execution_status, record.classification) == ("disabled", "skipped", None)
    state = world.stores.security.get_state(document_id)
    assert (state.assessment_state, state.classification, state.approval_state) == (
        "skipped", None, ApprovalState.NOT_REQUIRED)
    assert state.assessment_coverage.state == "unknown"


def test_disabled_keeps_an_assessed_document_as_it_is(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.run()
    use_mode(world.stores, "disabled")
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.run()
    assert [record.mode for record in _records(world, document_id)] == ["document"]
    assert world.stores.security.get_state(document_id).assessment_state == "succeeded"


@pytest.fixture
def api(world, tmp_path):
    app = create_app(Config(tmp_path / "data", access_key="k" * 32, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)
    client, csrf = signed_in(app)
    yield Api(client, csrf)
    client.__exit__(None, None, None)


def test_turning_the_assessment_on_again_judges_the_skipped_documents(api, world):
    assert api.send("PUT", "/v1/security-assessment-settings", ADMIN, additional_instructions=None,
                    mode="disabled").json()["mode"] == "disabled"
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.run()
    assert world.stores.security.get_state(document_id).assessment_state == "skipped"
    saved = api.send("PUT", "/v1/security-assessment-settings", ADMIN, additional_instructions=None, mode="document")
    assert saved.status_code == 200 and saved.json()["mode"] == "document"
    world.run()
    state = world.stores.security.get_state(document_id)
    assert state.assessment_state == "succeeded" and state.classification == "general"
    assert [record.mode for record in _records(world, document_id)] == ["disabled", "document"]


def test_a_mode_that_does_not_exist_is_refused(api):
    assert api.client.get("/v1/security-assessment-settings", headers=api.headers()).json()["mode"] == "document"
    refused = api.send("PUT", "/v1/security-assessment-settings", ADMIN, additional_instructions=None,
                       mode="content")
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "INVALID_REQUEST"


def test_a_lost_lease_records_nothing_and_leaves_the_retry_to_the_job(stores):
    """The judgment outlives the document version's lease and another caller takes it: nothing is recorded."""
    from datetime import timedelta

    from indexer.store.security.interface import document_lease_key

    register(stores)
    sha = stores.documents.get_document("d1").document.file.sha256

    def outlive(request):
        stores.clock.advance(minutes=6)
        stores.security.assessment_leases.acquire(("d1", document_lease_key(sha)), "other", timedelta(minutes=5))

    outcome = service(stores, FakeGateway("general", before=outlive)).assess_document(
        "d1", _units("가"), trigger="upload", requested_by=STORE_USER, generation=1,
        coverage=_complete)
    assert outcome.status == "unavailable" and stores.security.list_assessments("d1") == []


def test_an_item_carries_the_paragraphs_and_table_rows_it_is_judged_by_when_it_does_not_fit(world):
    """3.13 호출: the judgment units of a content unit are its paragraphs and table rows, and nothing else of it."""
    world.upload(docx_bytes("첫 문단의 내용입니다. " * 20, "둘째 문단의 내용입니다. " * 20,
                            table=[["항목", "값"], ["a", "1"], ["b", "2"]]))
    world.run()
    [request] = world.assessor.calls
    for judged in request.items:
        assert "\n".join(judged.parts) == judged.content["text"]
    parts = [part for judged in request.items for part in judged.parts]
    assert any("첫 문단" in part for part in parts) and not any("첫 문단" in part and "둘째 문단" in part
                                                              for part in parts)
    assert len([part for part in parts if ": a" in part]) == 1  # one row of the table, with its column headers
    assert not any(": a" in part and ": b" in part for part in parts)


# --- after a person's decision ------------------------------------------------------------------------------------

def _sensitive(world) -> str:
    document_id = world.upload(docx_bytes("기밀 계약 조건")).document_id
    world.run()
    return document_id


def _active(world, document_id):
    return world.stores.publication.generation_state(document_id).active_generation


def test_a_rejected_first_pass_is_published_when_the_admin_approves_it_after_all(world):
    document_id = _sensitive(world)
    approve(world, document_id, "rejected")
    world.run()
    assert _active(world, document_id) is None
    approve(world, document_id)
    world.run()
    assert world.phase(document_id) == "basic_published" and _active(world, document_id) == 1
    assert len(_records(world, document_id)) == 1


def test_an_approval_changed_before_the_publication_holds_it(world):
    from indexer.contract.jobs import JobKind

    document_id = _sensitive(world)
    approve(world, document_id)
    approve(world, document_id, "rejected")  # the publication is still queued
    world.run()
    assert _active(world, document_id) is None and world.jobs(document_id)[-1] == (JobKind.PUBLISH, "queued")
    approve(world, document_id)
    world.run()
    assert _active(world, document_id) == 1


def test_a_rejection_made_while_the_publication_runs_is_seen_at_its_commit(world, monkeypatch):
    """Made after the publication's last checkpoint: only the commit can still see it."""
    from indexer.ingestion.workers.context import JobContext

    document_id = _sensitive(world)
    approve(world, document_id)
    ending = JobContext.ending

    def rejected_before(ctx):
        monkeypatch.undo()
        approve(world, document_id, "rejected")
        return ending(ctx)

    monkeypatch.setattr(JobContext, "ending", rejected_before)
    world.run()
    assert _active(world, document_id) is None
    assert world.stores.security.get_state(document_id).approval_state == ApprovalState.REJECTED


def test_reprocessing_a_decided_document_reuses_its_judgment(world):
    document_id = _sensitive(world)
    approve(world, document_id)
    world.run()
    calls = len(world.assessor.calls)
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", from_step="assess_security")
    world.run()
    assert len(world.assessor.calls) == calls and len(_records(world, document_id)) == 1
    assert _active(world, document_id) == 2
    assert world.stores.security.get_state(document_id).approval_state == ApprovalState.APPROVED


def test_changing_an_approval_to_a_rejection_ends_the_unfinished_reprocess(world):
    from indexer.contract.jobs import JobKind

    document_id = _sensitive(world)
    approve(world, document_id)
    world.run()
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.run(without=(JobKind.PUBLISH,))
    approve(world, document_id, "rejected")
    assert world.jobs(document_id)[-1] == (JobKind.PUBLISH, "cancelled")
    approve(world, document_id)
    world.run()
    assert _active(world, document_id) == 1 and world.jobs(document_id)[-1] == (JobKind.PUBLISH, "cancelled")


def test_a_decision_changed_while_the_publication_commits_waits_for_it(world, monkeypatch):
    """The commit and the decision never cross: the commit sees the decision, or the decision follows it."""
    import threading

    from indexer.store.errors import StoreError

    document_id = _sensitive(world)
    approve(world, document_id)
    commit, waited, refused = world.stores.publication.commit, [], []

    def reject():
        try:
            approve(world, document_id, "rejected")
        except StoreError as error:  # the publication changed the state the admin had read
            refused.append(error.code)

    thread = threading.Thread(target=reject)

    def committing(*args):
        manifest = commit(*args)
        thread.start()
        thread.join(0.3)
        waited.append(thread.is_alive())
        return manifest

    monkeypatch.setattr(world.stores.publication, "commit", committing)
    world.run()
    thread.join(10)
    assert waited == [True] and not thread.is_alive()
    assert refused in ([], ["SECURITY_DECISION_STALE"])
    if refused:
        approve(world, document_id, "rejected")
    assert _active(world, document_id) == 1 and not world.ingestion.security.provisionable(document_id)


def test_a_reprocess_that_reads_other_content_judges_an_undecided_document_again(world, monkeypatch, tmp_path):
    from indexer.ingestion.routes import local
    from indexer.ingestion.workers import local_reading

    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.run()
    calls = len(world.assessor.calls)
    changed = tmp_path / "changed.docx"
    changed.write_bytes(docx_bytes("기밀 계약 조건"))
    monkeypatch.setattr(local_reading, "read_local", lambda path, fmt, reading=None: local.read_local(changed, fmt))
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.run()
    assert len(world.assessor.calls) == calls + 1 and len(_records(world, document_id)) == 2
    assert world.stores.security.get_state(document_id).approval_state == ApprovalState.PENDING
    assert _active(world, document_id) == 1  # the new content waits for the decision
