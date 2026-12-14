"""`source_reading` (contract 2.4, issue #56): what the uploader declared about how a text source is read, what was
applied and by what, and how a reprocess or a retry changes it. Memory stores (the PostgreSQL store is covered by
`tests/test_store_documents.py`)."""
import pytest
from indexer.contract.documents import SourceReading, SourceReadingChange
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.source_reading import apply_change, effective, fingerprint

from tests.support.agent import agent_world
from tests.test_text_formats import applied, dataset_table, delimited, elements, run_query


@pytest.fixture
def world(request):
    return agent_world(request, "memory")


def record_count(world, document_id) -> int:
    called = run_query(world, dataset_table(world, document_id), "select count(*) as n from t1")
    return int(called.result.output["rows"][0][0]["raw"])


@pytest.mark.parametrize("rows", [[["서울", "강남"], ["부산", "해운대"]],
                                  [["서울", "미정"], ["부산", "100"], ["대구", "200"]]])
def test_a_table_nobody_declared_a_header_for_keeps_every_record_in_sql(world, rows):
    """The first row is data unless it was declared to be the header — in a small table as in a large one."""
    document_id = world.upload(delimited(rows), name="t.csv").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert record_count(world, document_id) == len(rows)
    assert applied(world, document_id, "header")["value"] == "none"


def test_a_file_with_an_uneven_row_is_read_with_the_declared_delimiter_and_the_ragged_row_is_said(world, tmp_path):
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.failures import DocumentFailed
    from indexer.ingestion.routes.local import read_local
    path = tmp_path / "u.csv"
    path.write_bytes("id;부서;금액\r\n1;영업\r\n2;개발;200\r\n".encode())
    with pytest.raises(DocumentFailed):  # not told from the file: nothing vouches for the semicolon
        read_local(path, DocumentFormat.CSV)
    content = read_local(path, DocumentFormat.CSV, SourceReading(delimiter=";"))
    assert content.notes["source_reading"]["delimiter"] == {"value": ";", "basis": "declared"}
    assert any("열 수" in item for item in content.notes["limitations"])  # per-row widths are checked apart


def test_an_unclosed_quote_stops_the_document_instead_of_merging_the_records_after_it(world):
    data = '이름,비고\r\n김,"끝나지 않은 인용\r\n이,둘째\r\n박,셋째\r\n'.encode()
    document_id = world.upload(data, name="q.csv").document_id
    world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and not elements(world, document_id)


def test_utf16_without_a_mark_is_refused_at_upload_and_read_when_declared(world):
    data = "가나다라 마바사\n".encode("utf-16-le")
    with pytest.raises(IngestionError) as error:
        world.upload(data, name="u.txt")
    assert error.value.code == "INVALID_FORMAT"
    document_id = world.upload(data, name="u.txt", source_reading={"text_encoding": "utf-16-le"}).document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert applied(world, document_id) == {"value": "UTF-16LE", "basis": "declared"}
    assert world.stores.documents.get_document(document_id).document.source_reading.text_encoding == "utf-16-le"


def test_a_declaration_the_file_contradicts_is_refused_at_upload(world):
    with pytest.raises(IngestionError):
        world.upload("가나다 라마바\n".encode("cp949"), name="u.txt", source_reading={"text_encoding": "utf-8"})
    with pytest.raises(IngestionError):  # a field the format does not have
        world.upload(b"a b c\n", name="u.txt", source_reading={"delimiter": ";"})
    with pytest.raises(IngestionError):
        world.upload(b"a,b\n", name="u.csv", source_reading={"header": "maybe"})


def test_the_declaration_changes_by_what_a_request_says():
    current = SourceReading(text_encoding="cp949", delimiter=";")
    fmt = __import__("indexer.contract.documents", fromlist=["DocumentFormat"]).DocumentFormat.CSV
    assert apply_change(current, SourceReadingChange(header="first_row"), fmt) == SourceReading(
        text_encoding="cp949", delimiter=";", header="first_row")  # what is left out is kept
    assert apply_change(current, SourceReadingChange(delimiter="auto"), fmt) == SourceReading(text_encoding="cp949")
    assert apply_change(current, SourceReadingChange(text_encoding="auto", delimiter="auto"), fmt) is None
    assert fingerprint(None) is None and fingerprint(current) != fingerprint(SourceReading(text_encoding="cp949"))


# --- retry and reprocess ----------------------------------------------------------------------------------------

AMBIGUOUS = b"a;b|c\nd;e|f\n"  # no delimiter of its own: two others fit equally


def declared_of(world, document_id):
    return world.stores.documents.get_document(document_id).document.source_reading


def test_a_failed_document_is_retried_with_a_declaration_and_then_published(world):
    from tests.support.ingestion import context
    document_id = world.upload(AMBIGUOUS, name="y.csv").document_id
    world.run()
    assert world.phase(document_id) == "failed" and declared_of(world, document_id) is None
    with pytest.raises(IngestionError):  # a setting the format does not have is refused, nothing changes
        world.ingestion.control.retry(context(), document_id, {"text_encoding": "nonsense"})
    assert world.phase(document_id) == "failed"
    world.ingestion.control.retry(context(), document_id, {"delimiter": ";"})
    assert declared_of(world, document_id) == SourceReading(delimiter=";")
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert applied(world, document_id, "delimiter") == {"value": ";", "basis": "declared"}


def reprocess(world, document_id, change=None):
    from tests.support.ingestion import context
    result = world.ingestion.control.reprocess(context(), document_id, reason="user_request", source_reading=change)
    world.run()
    return result


def test_a_reprocess_keeps_the_declaration_changes_it_or_takes_it_back_and_it_is_the_documents_once_published(world):
    document_id = world.upload(delimited([["부서", "금액"], ["영업", "10"]]), name="d.csv",
                               source_reading={"header": "first_row"}).document_id
    world.run()
    assert declared_of(world, document_id) == SourceReading(header="first_row")
    reprocess(world, document_id)  # nothing said: what was declared stays
    assert declared_of(world, document_id) == SourceReading(header="first_row")
    reprocess(world, document_id, {"text_encoding": "utf-8"})  # one field changes, the others are kept
    assert declared_of(world, document_id) == SourceReading(text_encoding="utf-8", header="first_row")
    assert applied(world, document_id) == {"value": "UTF-8", "basis": "declared"}
    reprocess(world, document_id, {"text_encoding": "auto", "header": "auto"})  # back to what is told from the file
    assert declared_of(world, document_id) is None
    assert applied(world, document_id, "header") == {"value": "none", "basis": "not_declared"}


def test_a_reprocess_that_takes_back_a_needed_delimiter_fails_and_keeps_the_declaration_and_the_generation(world):
    document_id = world.upload(delimited([["부서", "금액"], ["영업", "10"]], ";"), name="d.csv",
                               source_reading={"delimiter": ";"}).document_id
    world.run()
    before = [element.text for element in elements(world, document_id)]
    reprocess(world, document_id, {"delimiter": "auto"})  # the file alone does not tell it
    assert declared_of(world, document_id) == SourceReading(delimiter=";")
    assert [element.text for element in elements(world, document_id)] == before


def test_a_reprocess_that_fails_keeps_the_published_generation_and_the_declaration(world):
    from tests.test_text_formats import TEXT
    document_id = world.upload(TEXT.encode("cp949"), name="d.txt").document_id
    world.run()
    before = [element.text for element in elements(world, document_id)]
    result = reprocess(world, document_id, {"text_encoding": "utf-8"})  # the file does not decode as that
    assert result["accepted"]
    assert declared_of(world, document_id) is None  # not taken
    assert [element.text for element in elements(world, document_id)] == before  # still the generation published
    assert world.phase(document_id) == "basic_published"


def test_effective_reading_is_the_jobs_when_it_has_one_else_the_documents(world):
    document_id = world.upload(delimited([["a", "b"]]), name="d.csv", source_reading={"header": "first_row"}).document_id
    record = world.stores.documents.get_document(document_id)
    assert effective(record.document, {}) == SourceReading(header="first_row")
    assert effective(record.document, {"source_reading": {"delimiter": ";"}}) == SourceReading(delimiter=";")
    assert effective(record.document, {"source_reading": {}}) is None


def test_a_column_of_a_csv_without_a_declared_header_is_kept_whatever_its_values(world):
    """The columns of the source exist whether or not they hold values."""
    rows = [["서울", "", "강남"], ["부산", "", "해운대"], ["대구", "", "수성"]]
    document_id = world.upload(delimited(rows), name="e.csv").document_id
    world.run()
    dataset = world.stores.table_datasets.get(dataset_table(world, document_id).extension.data["dataset_id"])
    assert [column.name for column in dataset.columns] == ["열1", "열2", "열3"] and dataset.row_count == 3


@pytest.mark.parametrize("text,expected", [
    ("a,b\n1,2\n", (",", "extension")),                       # the extension's delimiter splits every record
    ("id,tag;g\n1,a;b\n", (",", "extension")),                # so does another: that is no reason to doubt it
    ("x\ny\n", (",", "extension")),                            # nothing splits: one column
    ("id;부서;금액\n1\n2;개발;200\n", (",", "undetermined")),  # only another candidate splits: nobody can vouch
    ("a;b\n1,5;2,5\n3,5;4,5\n", (",", "undetermined")),      # a semicolon file with decimal commas
    ("x\n1;2\n3\n", (",", "undetermined")),                   # a one-column file whose value holds a semicolon
    ("a;b|c\nd;e|f\n", (",", "undetermined")),
])
def test_another_delimiters_ability_to_split_is_never_the_delimiter(text, expected):
    """The delimiter is the extension's, confirmed by splitting every record; what only another candidate splits is
    not decided — the uploader declares it (`SourceReading.delimiter`)."""
    from indexer.parsing.delimited import detect_delimiter
    assert detect_delimiter(text, ",") == expected


@pytest.mark.parametrize("big", [False, True])
def test_a_bigtiff_is_accepted_at_upload(tmp_path, big):
    import io

    from indexer.ingestion.formats import detect_format
    from PIL import Image
    pages = [Image.new("L", (8, 8), shade) for shade in (10, 200)]
    buffer = io.BytesIO()
    pages[0].save(buffer, format="TIFF", save_all=True, append_images=pages[1:], big_tiff=big)
    path = tmp_path / "s.tif"
    path.write_bytes(buffer.getvalue())
    assert detect_format(path, "s.tif").format.value == "tiff"


def test_a_declared_header_row_or_its_absence_is_not_reclassified_by_how_the_row_looks(world):
    """A first row with one value looks like a title to the analysis of document tables; the declaration is the
    source's own statement of what it is."""
    rows = [["서울", "", ""], ["부산", "영업", "100"], ["대구", "관리", "200"]]
    undeclared = world.upload(delimited(rows), name="a.csv").document_id
    declared = world.upload(delimited(rows), name="b.csv", source_reading={"header": "first_row"},
                            allow_duplicate=True).document_id
    world.run()
    assert record_count(world, undeclared) == 3  # the first row is a record
    table = dataset_table(world, declared)
    dataset = world.stores.table_datasets.get(table.extension.data["dataset_id"])
    assert dataset.row_count == 2 and dataset.columns[0].name == "서울"  # the first row names the columns


@pytest.mark.parametrize("header", [None, "first_row"])
def test_a_column_of_a_csv_is_kept_with_or_without_a_declared_header(world, header):
    rows = [["부서", "", "지역"], ["영업", "", "서울"], ["관리", "", "부산"]]
    reading = {"header": header} if header else None
    document_id = world.upload(delimited(rows), name="e.csv", source_reading=reading).document_id
    world.run()
    dataset = world.stores.table_datasets.get(dataset_table(world, document_id).extension.data["dataset_id"])
    assert len(dataset.columns) == 3 and dataset.row_count == (2 if header else 3)


@pytest.mark.parametrize("rows,records", [
    ([["부서", "금액"]], 0),                                   # a header and nothing else: no record
    ([["", ""], ["영업", "10"], ["관리", "20"]], 2),           # a header whose values are all empty
])
def test_a_declared_header_is_the_first_row_whether_it_has_values_or_data_follows(rows, records):
    from dataclasses import replace

    from indexer.tables.grid import grid_from_rows
    from indexer.tables.structure import analyze
    grid = grid_from_rows(rows, header_rows=1)
    grid = replace(grid, signals=replace(grid.signals, source_columns=True))
    structure = analyze(grid)
    assert structure.header_rows == (0,) and sum(kind == "data" for kind in structure.row_kinds) == records
