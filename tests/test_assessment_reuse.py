"""#61: published content is assessed during ingestion with the items every provision check asks, so questions read
the assessment records instead of assessing (memory and PostgreSQL stores, fake assessor and layout parser)."""
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import SourceLocation
from indexer.security.elements import TABLE_BLOCK_ROWS, element_check_items, table_block_items

from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    ADMIN,
    USER,
    content_world,
    context,
    docx_bytes,
    memory_world,
    pdf_bytes,
    postgres_world,
)

# #61 tests the element-level (`content`) assessment mode (3.13 #51)
world = implementations(memory=content_world(memory_world), postgres=content_world(postgres_world))


def _published_items(w, document_id):
    elements = w.stores.models.list_elements(document_id, 1).items
    return [item for element in elements for item in element_check_items(element)]


def _run_jobs(w, count):
    worker = w.ingestion.worker(owner="w")
    for _ in range(count):
        worker.run_once()


def test_table_blocks_are_fixed_row_ranges_whatever_their_content():
    """#61 review R02/R03: a block is the rows `TABLE_BLOCK_ROWS * k ...`; its identity does not move with its
    content, and a cell's stored value is judged with its shown text when they differ."""
    from indexer.security.elements import TableCell

    location = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind=SourceUnitKind.SHEET)
    cells = [TableCell(0, 0, 1, 1, "부서", None, True), TableCell(0, 1, 1, 1, "금액", None, True),
             TableCell(1, 1, 1, 1, "123457", "123456.789123", False),
             TableCell(TABLE_BLOCK_ROWS, 0, 1, 1, "다음 블록", None, False)]
    first, second = table_block_items(location, "e1", cells)
    assert [cell[:2] for cell in first.content["cells"]] == [[0, 0], [0, 1], [1, 1]]
    assert [1, 1, 1, 1, "123457", "123456.789123", False] in first.content["cells"]
    assert (first.subject.element_range.row_range.start_row, second.subject.element_range.row_range.start_row) == (
        0, TABLE_BLOCK_ROWS)
    changed = table_block_items(location, "e1", [TableCell(0, 0, 1, 1, "부서", None, True),
                                                 TableCell(TABLE_BLOCK_ROWS, 0, 1, 1, "바뀐 값", None, False)])
    assert [item.subject for item in changed] == [first.subject, second.subject]
    assert table_block_items(location, "e1", list(reversed(cells))) == [first, second]  # the same cells, items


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
