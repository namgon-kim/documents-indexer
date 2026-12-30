"""#51 review: the document assessment records what it judged, judges a table by its real rows, registers every
document the disabled mode left unassessed, and judges a document version once (contract 3.13, 2.10)."""
import io

import pytest
from indexer.config import Config
from indexer.contract.values import Completeness
from openpyxl import Workbook

from apps.api.main import create_app
from tests.support.api import Api, signed_in
from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context, docx_bytes, memory_world, postgres_world, use_mode
from tests.support.store_data import USER as STORE_USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_security_service import FakeGateway, item, register, service

world = implementations(memory=memory_world, postgres=postgres_world)
stores = implementations(memory=memory_stores, postgres=postgres_stores)


def staff_sheet(rows: int = 300) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.append(["사번", "성명", "부서"])
    for index in range(rows):
        sheet.append([f"E{index:05d}", f"이름{index}", "개발"])
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


def _judged_by(stores, gateway, units, seen):
    def coverage(judged):
        seen.append(None if judged is None else sorted(judged))
        return Completeness(state="complete", reasons=[])

    return service(stores, gateway).assess_document("d1", units, trigger="upload", requested_by=STORE_USER,
                                                    generation=1, coverage=coverage)


# --- 1: the coverage is what was judged ----------------------------------------------------------------------------

def test_a_unit_without_a_result_is_not_recorded_as_judged_even_when_the_document_is_sensitive(stores):
    from indexer.contract.errors import make_error
    from indexer.security import AssessorReply

    register(stores)
    reply = AssessorReply(status="output", output={
        "classification": "sensitive", "confidence": 0.9, "findings": [],
        "items": [{"index": 1, "classification": "sensitive"}]},
        failures={0: make_error("DEPENDENCY_UNAVAILABLE", "down")})
    seen = []
    outcome = _judged_by(stores, FakeGateway(reply), [item("u1", "가"), item("u2", "나")], seen)
    assert outcome.state.classification == "sensitive" and seen == [[1]]
    [record] = stores.security.list_assessments("d1")
    assert [target.source_range.source_unit_ids for target in record.target.items] == [["u2"]]


def test_a_reused_judgment_covers_only_the_content_it_judged(stores):
    """A decided document read again with more content: its judgment is reused (no call), the new content is not
    judged."""
    register(stores)
    first, seen = FakeGateway("sensitive"), []
    _judged_by(stores, first, [item("u1", "처음 읽은 내용")], seen)
    state = stores.security.get_state("d1")
    service(stores).decide(context(ADMIN), "d1", state.approval_basis_assessment_ids, state.state_version,
                           "approved", "checked")
    again = FakeGateway()
    outcome = _judged_by(stores, again, [item("u1", "처음 읽은 내용"), item("u2", "새로 읽은 내용")], seen)
    assert outcome.status == "reused" and again.calls == [] and seen == [[0], [0]]


def test_a_skipped_document_processed_again_under_disabled_stays_unknown(world):
    use_mode(world.stores, "disabled")
    document_id = world.upload(docx_bytes("본문")).document_id
    world.run()
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.run()
    state = world.stores.security.get_state(document_id)
    assert state.assessment_state == "skipped" and state.assessment_coverage.state == "unknown"


# --- 3: a table is read as its header and first rows ---------------------------------------------------------------

def test_a_large_table_is_judged_by_its_header_and_first_fifty_rows(world):
    document_id = world.upload(staff_sheet(), name="staff.xlsx").document_id
    world.run()
    [request] = world.assessor.calls
    text = "\n".join(str(unit.content.get("text")) for unit in request.items)
    assert "[column header] 0,0: 사번\n[column header] 0,1: 성명\n[column header] 0,2: 부서" in text
    assert "50,0: E00049" in text and "51,0" not in text and "E00050" not in text
    assert "… (250행 생략)" in text and "300행" not in text  # never the search summary of the table
    ranges = world.stores.security.get_state(document_id).assessment_coverage.unconfirmed_ranges
    [rows] = [item.range.row_range for item in ranges if getattr(item, "range", None) is not None]
    assert (rows.start_row, rows.end_row) == (51, 300)


def test_the_overview_reads_a_large_table_as_its_header_and_first_rows(request):
    from tests.test_overview_completeness import _publish, _world

    w = _world(request)
    _publish(w, staff_sheet(), name="staff.xlsx")
    inputs = "\n".join(w.summarizer.inputs)
    assert "[column header] 0,0: 사번" in inputs and "1,0: E00000" in inputs and "… (250행 생략)" in inputs


# --- 2: no skipped document misses its re-assessment ---------------------------------------------------------------

def test_a_document_processing_when_the_assessment_is_turned_on_is_judged_when_it_ends(world):
    use_mode(world.stores, "disabled")
    document_id = world.upload(docx_bytes("본문")).document_id
    worker = world.ingestion.worker(owner="w")
    worker.run_once()  # inspect
    worker.run_once()  # extract: skipped; its publication waits in the queue
    assert world.stores.security.get_state(document_id).assessment_state == "skipped"
    world.ingestion.security.save_settings(None, ADMIN, mode="document")
    assert world.ingestion.control.reassess_skipped() == []  # still processing: registered when it ends
    world.run()
    state = world.stores.security.get_state(document_id)
    assert state.assessment_state == "succeeded" and state.classification == "general"


@pytest.fixture
def api(world, tmp_path):
    app = create_app(Config(tmp_path / "data", access_key="k" * 32, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)
    client, csrf = signed_in(app)
    yield Api(client, csrf)
    client.__exit__(None, None, None)


def test_a_save_whose_registration_fails_is_not_saved(api, world, monkeypatch):
    use_mode(world.stores, "disabled")
    document_id = world.upload(docx_bytes("본문")).document_id
    world.run()

    def broken():
        raise RuntimeError("registration failed")

    monkeypatch.setattr(world.ingestion.control, "reassess_skipped", broken)
    response = api.send("PUT", "/v1/security-assessment-settings", ADMIN, additional_instructions=None,
                        mode="document")
    assert response.status_code == 500
    assert world.ingestion.security.mode() == "disabled"  # the save went back with the registration
    assert world.stores.security.get_state(document_id).assessment_state == "skipped"


# --- 4: one judgment per document version ---------------------------------------------------------------------------

def test_a_judgment_finished_while_waiting_for_the_lease_is_reused(stores):
    register(stores)
    other, seen = service(stores, FakeGateway()), []
    leases = stores.security.assessment_leases
    acquire, raced = leases.acquire, []

    def racing(key, owner, ttl):
        if not raced:  # another caller judges the same version between the reuse check and this lease
            raced.append(True)
            other.assess_document("d1", [item("u1", "가")], trigger="upload", requested_by=STORE_USER,
                                  generation=1, coverage=lambda judged: Completeness(state="complete", reasons=[]))
        return acquire(key, owner, ttl)

    leases.acquire = racing
    late = FakeGateway()
    outcome = _judged_by(stores, late, [item("u1", "가")], seen)
    assert outcome.status == "reused" and late.calls == [] and len(stores.security.list_assessments("d1")) == 1


# --- second review --------------------------------------------------------------------------------------------------

def _preview_of(w, document_id):
    from indexer.ingestion.table_preview import table_previews

    found = table_previews(w.stores, w.stores.models.list_elements(document_id, 1).items)
    [preview] = found.previews.values()
    return preview


def test_a_row_the_cell_cap_cut_is_neither_shown_nor_counted(world, monkeypatch):
    """The cells read of a large table stop at a cap: a row it cut is left out with the rest, and the unassessed
    range starts at that row (100 cells: the header's 3, then 32 rows whole and one cut)."""
    from indexer.datasets import access

    document_id = world.upload(staff_sheet(), name="staff.xlsx").document_id
    world.run()
    monkeypatch.setattr(access, "MAX_CELLS", 100)
    preview = _preview_of(world, document_id)
    assert (preview.shown_rows, preview.first_omitted_row) == (32, 33)
    assert "32,2: 개발" in preview.text and "33,0" not in preview.text and "… (268행 생략)" in preview.text


def test_a_table_keeps_its_positions_merged_cells_and_stored_values(world):
    """A large table is read in the table structure of the assessment: every cell at its position (an empty cell
    shifts nothing), a value merged over two rows read with both, the stored value beside a formatted one."""
    book = Workbook()
    sheet = book.active
    sheet.append(["성명", "비고", "금액"])
    for index in range(300):
        sheet.append([f"이름{index}", None, 1234.5 + index])
        sheet.cell(row=index + 2, column=3).number_format = "#,##0"
    sheet["B2"] = "공통 비고"
    sheet.merge_cells("B2:B3")
    data = io.BytesIO()
    book.save(data)
    document_id = world.upload(data.getvalue(), name="merged.xlsx").document_id
    world.run()
    text = _preview_of(world, document_id).text
    assert "[column header] 0,2: 금액\n1,0: 이름0\n1,1: 공통 비고\n1,2: 1,235\n1,2 value: 1234.5" in text
    assert "[from above] 1,1: 공통 비고\n2,0: 이름1" in text  # the merged value read with the row it reaches into
    assert "4,0: 이름3\n4,2: 1,238" in text  # the empty column keeps its place: the amount stays under its header


def test_a_reprocess_that_ends_in_failure_registers_the_reassessment(world, monkeypatch):
    """The document was being reprocessed when the assessment was turned back on; its reprocess failed for good: the
    job's end registers the re-assessment (`JobContext.ending`), whatever branch ended it."""
    from indexer.ingestion.failures import DocumentFailed
    from indexer.ingestion.workers import extract

    use_mode(world.stores, "disabled")
    document_id = world.upload(docx_bytes("본문")).document_id
    world.run()
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    world.ingestion.security.save_settings(None, ADMIN, mode="document")
    assert world.ingestion.control.reassess_skipped() == []  # a reprocess is waiting: registered when it ends
    original, failed = extract.parser_output, []

    def failing_once(ctx, record):
        if not failed:
            failed.append(True)
            from indexer.contract.errors import make_error
            from indexer.contract.ingestion import FailureReason, UserAction
            raise DocumentFailed(FailureReason.CORRUPTED, make_error("INTERNAL_ERROR", "broken"),
                                 UserAction.CONTACT_OPERATOR)
        return original(ctx, record)

    monkeypatch.setattr(extract, "parser_output", failing_once)
    world.run()
    state = world.stores.security.get_state(document_id)
    assert state.assessment_state == "succeeded"  # judged by the re-assessment its failed reprocess registered


def test_a_failed_reassessment_does_not_register_itself_again(world, monkeypatch):
    from indexer.ingestion.failures import DocumentFailed
    from indexer.ingestion.workers import extract

    use_mode(world.stores, "disabled")
    document_id = world.upload(docx_bytes("본문")).document_id
    world.run()

    def broken(ctx, record):
        from indexer.contract.errors import make_error
        from indexer.contract.ingestion import FailureReason, UserAction
        raise DocumentFailed(FailureReason.CORRUPTED, make_error("INTERNAL_ERROR", "broken"),
                             UserAction.CONTACT_OPERATOR)

    monkeypatch.setattr(extract, "parser_output", broken)
    world.ingestion.security.save_settings(None, ADMIN, mode="document")
    assert len(world.ingestion.control.reassess_skipped()) == 1
    world.run()
    extracts = [job for job in world.stores.jobs.list_for_document(document_id) if job.job.job_kind == "extract"]
    assert [job.status.value for job in extracts][-1] == "failed" and len(extracts) == 2  # no loop of retries
    assert world.stores.security.get_state(document_id).assessment_state == "skipped"


# --- third review: the source table, never its SQL records; re-registration by what was judged ---------------------

def _sheet(header, rows, *, formats=None) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.append(header)
    for index, row in enumerate(rows):
        sheet.append(row)
        for column, number_format in (formats or {}).items():
            sheet.cell(row=index + 2, column=column).number_format = number_format
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


def test_a_cross_tab_is_counted_by_its_source_rows_not_its_records(world):
    """A cross tab's records (one per data cell) outnumber its rows: the rows left out are the source table's."""
    from indexer.datasets.access import shared_access

    document_id = world.upload(_sheet(["구분", "2021", "2022", "2023"],
                                      [[f"항목{index}", index, index + 1, index + 2] for index in range(300)]),
                               name="cross.xlsx").document_id
    world.run()
    [table] = world.stores.models.list_elements(document_id, 1, element_type="table").items
    assert shared_access(world.stores).dataset(table).row_count == 900  # the SQL records
    preview = _preview_of(world, document_id)
    assert (preview.shown_rows, preview.omitted_rows) == (50, 250) and "… (250행 생략)" in preview.text


def test_a_table_without_records_is_read_from_its_source_cells(world, monkeypatch):
    """A table whose structure was not resolved has source cells but no records: its rows are still read."""
    from indexer.datasets.access import DatasetAccess

    document_id = world.upload(staff_sheet(), name="staff.xlsx").document_id
    world.run()
    found = DatasetAccess.dataset

    def without_records(self, element):
        dataset = found(self, element)
        return dataset and dataset.model_copy(update={"row_count": 0})

    monkeypatch.setattr(DatasetAccess, "dataset", without_records)
    preview = _preview_of(world, document_id)
    assert "50,0: E00049" in preview.text and preview.omitted_rows == 250


def test_a_small_dataset_table_gives_its_stored_values_too(world):
    """A small dataset table is read from the same source cells as a large one: the stored value beside the shown."""
    document_id = world.upload(_sheet(["성명", "금액"], [[f"이름{index}", 1234.5 + index] for index in range(5)],
                                      formats={2: "#,##0"}), name="small.xlsx").document_id
    world.run()
    text = _preview_of(world, document_id).text
    assert "1,1: 1,235\n1,1 value: 1234.5" in text and "생략" not in text


def test_a_reassessment_that_ran_disabled_is_registered_again_at_its_end(world):
    """The mode went off and on again while the re-assessment ran: it judged nothing (disabled at its judgment
    step), so its end registers the document again and the next one judges it."""
    use_mode(world.stores, "disabled")
    document_id = world.upload(docx_bytes("본문")).document_id
    world.run()
    security, control = world.ingestion.security, world.ingestion.control
    security.save_settings(None, ADMIN, mode="document")
    assert len(control.reassess_skipped()) == 1
    security.save_settings(None, ADMIN, mode="disabled")
    original, switched = security.assess_document, []

    def then_on_again(*args, **kwargs):
        outcome = original(*args, **kwargs)
        if not switched:
            switched.append(outcome.status)
            security.save_settings(None, ADMIN, mode="document")
            assert control.reassess_skipped() == []  # still running: registered when it ends
        return outcome

    security.assess_document = then_on_again
    world.run()
    assert switched == ["kept"]
    assert world.stores.security.get_state(document_id).assessment_state == "succeeded"


def test_a_reassessment_whose_publication_fails_after_a_disabled_step_is_registered(world, monkeypatch):
    """The judgment step ran disabled and the publication after it failed: the step's result holds for the whole
    pass, so the failed publication registers the document again."""
    from indexer.contract.jobs import JobKind
    from indexer.ingestion.failures import DocumentFailed
    from indexer.ingestion.scheduler import runner

    use_mode(world.stores, "disabled")
    document_id = world.upload(docx_bytes("본문")).document_id
    world.run()
    security, control = world.ingestion.security, world.ingestion.control
    security.save_settings(None, ADMIN, mode="document")
    assert len(control.reassess_skipped()) == 1
    security.save_settings(None, ADMIN, mode="disabled")
    run, failed = runner.HANDLERS[JobKind.PUBLISH], []

    def failing_once(ctx):
        if not failed:
            failed.append(True)
            security.save_settings(None, ADMIN, mode="document")
            from indexer.contract.errors import make_error
            from indexer.contract.ingestion import FailureReason, UserAction
            raise DocumentFailed(FailureReason.CORRUPTED, make_error("INTERNAL_ERROR", "broken"),
                                 UserAction.CONTACT_OPERATOR)
        return run(ctx)

    monkeypatch.setitem(runner.HANDLERS, JobKind.PUBLISH, failing_once)
    world.run()
    assert failed and world.stores.security.get_state(document_id).assessment_state == "succeeded"


# --- fourth review: a source cells read is the cells layer alone; the rows left out start where the source says ----

def test_a_source_cells_read_never_touches_the_records_layer(world, monkeypatch):
    """The records layer's file cannot be read: the source cells are read all the same, without fetching it."""
    from indexer.datasets import query
    from indexer.datasets.access import shared_access

    document_id = world.upload(staff_sheet(), name="staff.xlsx").document_id
    world.run()
    [table] = world.stores.models.list_elements(document_id, 1, element_type="table").items
    records = {file.object_key for file in shared_access(world.stores).dataset(table).files if file.layer == "records"}
    assert records
    fetched, original = [], query.local_file

    def local_file(objects, key):
        fetched.append(key)
        if key in records:
            raise OSError("the records layer is unavailable")
        return original(objects, key)

    monkeypatch.setattr(query, "local_file", local_file)
    preview = _preview_of(world, document_id)
    assert "50,0: E00049" in preview.text and preview.omitted_rows == 250
    assert fetched and not records & set(fetched)


def test_rows_none_of_which_was_read_are_left_out_from_the_first_one(world, monkeypatch):
    """The cell cap leaves room for the header cells only: no data row is read, and the rows left out start at the
    first data row the source has (never after a header row's position)."""
    from indexer.datasets import access

    document_id = world.upload(staff_sheet(), name="staff.xlsx").document_id
    world.run()
    monkeypatch.setattr(access, "MAX_CELLS", 3)  # the 3 header cells
    preview = _preview_of(world, document_id)
    assert (preview.shown_rows, preview.omitted_rows, preview.first_omitted_row, preview.last_row) == (0, 300, 1, 300)
    assert "[column header] 0,0: 사번" in preview.text and "… (300행 생략)" in preview.text


def test_the_rows_left_out_are_the_ones_the_source_names():
    """A header row after the data (a repeated header) says nothing of where the unread rows start."""
    from indexer.ingestion.table_preview import preview
    from indexer.security.elements import TableCell

    cells = [TableCell(0, 0, 1, 1, "사번", None, True), TableCell(40, 0, 1, 1, "사번", None, True)]
    found = preview(cells, data_rows=98, first_omitted=1, last_row=99)
    assert (found.shown_rows, found.omitted_rows, found.first_omitted_row) == (0, 98, 1)
    assert "40,0" not in found.text  # a header past the rows shown heads rows not shown
    with pytest.raises(ValueError):
        preview(cells, data_rows=98, first_omitted=None, last_row=99)  # rows left out need their start


# --- fifth review ---------------------------------------------------------------------------------------------------

def test_content_read_anew_under_disabled_is_unassessed_and_the_judgment_stands(world):
    """Reprocessed under `disabled` with another reading: what the judgment did not send is unassessed (3.13 판별
    범위), never rewritten to `unknown`, and nothing else of the state changes."""
    data = "부서;금액\r\n영업;10\r\n".encode()
    document_id = world.upload(data, name="d.csv", source_reading={"delimiter": ";"}).document_id
    world.run()
    before = world.stores.security.get_state(document_id)
    assert before.assessment_state == "succeeded" and before.assessment_coverage.state != "unknown"
    use_mode(world.stores, "disabled")
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                      source_reading={"header": "first_row"})
    world.run()
    after = world.stores.security.get_state(document_id)
    assert before.assessment_coverage.state == "complete" and after.assessment_coverage.state == "partial"
    assert (after.classification, after.latest_assessment_id) == (before.classification, before.latest_assessment_id)


def test_a_dataset_without_its_cells_layer_is_left_unread(world, monkeypatch):
    """Every ready dataset has its cells layer; one without it is a broken dataset, not a query to rewrite: the
    table is unread (and so unassessed), the read raising no wrong-typed error."""
    from indexer.datasets.access import DatasetAccess

    document_id = world.upload(staff_sheet(), name="staff.xlsx").document_id
    world.run()
    found = DatasetAccess.dataset

    def without_cells(self, element):
        dataset = found(self, element)
        return dataset and dataset.model_copy(update={"files": [file for file in dataset.files
                                                                if file.layer != "cells"]})

    monkeypatch.setattr(DatasetAccess, "dataset", without_cells)
    from indexer.ingestion.table_preview import table_previews

    found_previews = table_previews(world.stores, world.stores.models.list_elements(document_id, 1).items)
    assert not found_previews.previews and len(found_previews.unread) == 1
