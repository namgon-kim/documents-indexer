"""#61: published content is assessed during ingestion with the items every provision check asks, so questions read
the assessment records instead of assessing (memory and PostgreSQL stores, fake assessor and layout parser)."""
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import SourceLocation
from indexer.security.elements import TABLE_PART_CHARS, element_check_items, table_part_items

from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context, docx_bytes, memory_world, pdf_bytes, postgres_world

world = implementations(memory=memory_world, postgres=postgres_world)


def _published_items(w, document_id):
    elements = w.stores.models.list_elements(document_id, 1).items
    return [item for element in elements for item in element_check_items(element)]


def _run_jobs(w, count):
    worker = w.ingestion.worker(owner="w")
    for _ in range(count):
        worker.run_once()


def test_table_parts_are_rows_in_order_cut_at_the_part_size():
    location = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind=SourceUnitKind.SHEET)
    row = "가" * (TABLE_PART_CHARS // 2)
    cells = [(0, 0, "부서"), (0, 1, "금액"), (1, 0, row), (2, 0, row), (3, 0, "짧은 값")]
    parts = table_part_items(location, cells)
    assert [[address for address, _ in part.content["cells"]] for part in parts] == [
        ["0,0", "0,1", "1,0"], ["2,0", "3,0"]]  # a row is never split, rows keep their order
    assert [part.content_hash for part in table_part_items(location, cells)] == [part.content_hash for part in parts]


def test_an_original_format_is_not_assessed_again_by_extraction(world):
    document_id = world.upload(docx_bytes("일반 본문입니다.", table=[["항목", "값"], ["a", "1"]])).document_id
    _run_jobs(world, 2)  # inspect, assess
    upload_calls = len(world.assessor.calls)
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert len(world.assessor.calls) == upload_calls  # the same model from the same content: the same items
    items = _published_items(world, document_id)
    assert items and all(world.ingestion.security.assessed(document_id, items))


def test_parsed_content_is_assessed_before_publication_and_questions_do_not_assess(world):
    world.parser.pages = {1: "Quarterly report, parsed differently", 2: "Annex"}
    document_id = world.upload(pdf_bytes("Quarterly report", "Annex"), name="r.pdf").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    items = _published_items(world, document_id)
    assert items and all(world.ingestion.security.assessed(document_id, items))
    calls = len(world.assessor.calls)
    check = world.ingestion.security.ensure_assessed(document_id, items, "query", context(USER), generation=1,
                                                     run_id="r1")
    assert set(check.statuses) == {"provisionable"} and len(world.assessor.calls) == calls


def test_parsed_content_that_needs_approval_holds_the_publication_until_the_decision(world):
    world.parser.pages = {1: "Quarterly report 기밀 annex"}  # only the parser reads the marked content
    document_id = world.upload(pdf_bytes("Quarterly report"), name="r.pdf").document_id
    world.run()
    state = world.stores.security.get_state(document_id)
    assert state.approval_state == "pending" and world.phase(document_id) != "basic_published"
    assert ("publish", "queued") in world.jobs(document_id)  # waits for the decision, generation sealed
    world.ingestion.security.decide(context(ADMIN), document_id, state.approval_basis_assessment_ids,
                                    state.state_version, "approved", "checked")
    world.run()
    assert world.phase(document_id) == "basic_published"
