"""Text encodings, CSV/TSV tables and multi-page TIFF through the real ingestion path (issue #56): what is
published, how it is cited, and what is refused with what to do. Memory stores (no SQL is involved)."""
import io
from pathlib import Path

import pytest
from indexer.contract.documents import DocumentFormat
from indexer.contract.enums import ElementType
from indexer.contract.tools import ToolOutcome
from indexer.element_types.bundle import element_ref
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.routes.local import read_local
from indexer.office_inspection import NATIVE_SHEET_LIMITS, SheetLimits
from PIL import Image

from tests.support.agent import agent_world
from tests.support.ingestion import context, memory_world
from tests.test_tools import Runner

TEXT = "2026년도 교육혁신 사업 계획\n\n설비비는 1,200원이며 일부는 변경될 수 있다.\n\n# 둘째 장\n\n연구비는 별도이다."


@pytest.fixture
def world(request):
    return agent_world(request, "memory")


def elements(world, document_id, element_type=None):
    kwargs = {"element_type": element_type} if element_type else {}
    return world.stores.models.list_elements(document_id, 1, **kwargs).items


def extract_result(world, document_id) -> dict:
    jobs = [job for job in world.stores.jobs.list_for_document(document_id) if job.job.job_kind.value == "extract"]
    return (jobs[-1].result if jobs else None) or {}  # the latest extraction: a retry or a reprocess reads again


def applied(world, document_id, field="text_encoding") -> dict:
    """The reading the extraction applied and by what it was decided (`{value, basis}`): in its result."""
    return extract_result(world, document_id)["source_reading"][field]


# --- text encodings -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,data,label", [
    ("a.txt", TEXT.encode("cp949"), "CP949(EUC-KR)"),
    ("b.md", TEXT.encode("euc-kr", errors="ignore"), "CP949(EUC-KR)"),
    ("c.txt", b"\xff\xfe" + TEXT.encode("utf-16-le"), "UTF-16LE"),
    ("d.md", b"\xfe\xff" + TEXT.encode("utf-16-be"), "UTF-16BE"),
    ("e.txt", b"\xef\xbb\xbf" + TEXT.encode("utf-8"), "UTF-8"),
    ("f.txt", TEXT.encode("utf-8"), "UTF-8"),
])
def test_korean_text_in_any_of_its_encodings_is_published_and_searched_without_garbled_letters(world, name, data,
                                                                                               label):
    from tests.support.search import ranked
    document_id = world.upload(data, name=name).document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    texts = [element.text for element in elements(world, document_id)]
    assert any("설비비는 1,200원이며" in text for text in texts) and not any("�" in text for text in texts)
    assert applied(world, document_id)["value"] == label  # recorded; the source is unchanged
    stored = world.stores.objects  # the original bytes are what was uploaded, whatever the encoding
    kept = [stored.local_path(key).read_bytes() for key in stored.list_keys("documents")
            if stored.local_path(key).is_file()]
    assert data in kept
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(ranked(snapshot, "연구비는 별도"))
    assert response.hits.items and response.hits.items[0].element_ref.document_id == document_id


def test_text_that_no_supported_encoding_reads_is_refused_with_what_to_do_and_nothing_is_stored(world):
    for data in ("caf\xe9 cr\xe8me\n".encode("latin-1"), b"\x00\x01\x02 bin", bytes(range(128, 256))):
        for name in ("a.txt", "a.md", "a.csv", "a.tsv"):
            with pytest.raises(IngestionError) as error:
                world.upload(data, name=name)
            assert error.value.code == "INVALID_FORMAT"
    with pytest.raises(IngestionError) as error:
        world.upload("caf\xe9 cr\xe8me\n".encode("latin-1"), name="a.txt")
    assert "UTF-8" in error.value.error.message  # the action
    assert world.stores.objects.list_keys("documents") == []


def test_a_text_that_breaks_late_is_refused_at_upload_because_the_whole_file_is_checked(world):
    data = ("가나다라 " * 300_000).encode("utf-8") + b"\xff\xfe\xfd broken"  # far beyond any probe
    with pytest.raises(IngestionError) as error:
        world.upload(data, name="late.txt")
    assert error.value.code == "INVALID_FORMAT" and "UTF-8" in error.value.error.message
    assert world.stores.objects.list_keys("documents") == []


def test_an_encoding_only_the_detector_found_is_said_to_be_a_detection_in_the_processing_record(world, tmp_path: Path):
    path = tmp_path / "x.txt"
    path.write_bytes(TEXT.encode("cp949"))
    content = read_local(path, DocumentFormat.TXT)
    assert content.notes["source_reading"]["text_encoding"]["basis"] == "ks_x_1001"
    assert any("자동 감지" in item for item in content.notes["limitations"])
    for data, basis in (("한글 문서\n".encode(), "valid_utf8"), (b"plain\n", "ascii"),
                        (b"\xff\xfe" + TEXT.encode("utf-16-le"), "signature")):
        path.write_bytes(data)
        content = read_local(path, DocumentFormat.TXT)
        assert content.notes["source_reading"]["text_encoding"]["basis"] == basis and "limitations" not in content.notes
    path.write_bytes(TEXT.encode("cp949"))
    document_id = world.upload(path.read_bytes(), name="x.txt").document_id
    world.run()
    assert applied(world, document_id)["basis"] == "ks_x_1001"


def test_short_cp949_text_is_not_published_as_a_guess(world):
    for word in ("대한민국", "김민수", "똠양꿍"):
        with pytest.raises(IngestionError) as error:
            world.upload(word.encode("cp949"), name="short.txt")
        assert error.value.code == "INVALID_FORMAT" and "UTF-8" in error.value.error.message
    assert world.stores.objects.list_keys("documents") == []


def test_a_large_csv_whose_hangul_starts_after_the_first_megabyte_is_read_in_cp949(world):
    body = "12345678,90123456\n" * 70_000  # > 1 MiB of ASCII
    paragraph = "2026년도 교육혁신 사업 계획서입니다. 설비비는 일부 변경될 수 있습니다. 담당자는 김민수입니다."
    data = b"a,b\n" + body.encode() + "\n".join(f"{paragraph} {index}번,{index}" for index in range(30)).encode("cp949")
    assert len(data) > 1024 * 1024
    document_id = world.upload(data, name="late.csv").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    dataset = world.stores.table_datasets.get(dataset_table(world, document_id).extension.data["dataset_id"])
    assert dataset.row_count == 70_000 + 1 + 30  # every record, the first line included
    assert applied(world, document_id)["value"] == "CP949(EUC-KR)"


# --- CSV and TSV ------------------------------------------------------------------------------------------------

CSV_ROWS = [["부서", "품목", "금액(원)", "수량"], ["영업", "장비", "100", "2"], ["영업", "소모품", "1,200", "5"],
            ["개발", "장비", "300", "1"]]


def delimited(rows, delimiter=",", encoding="utf-8", header=True) -> bytes:
    import csv
    buffer = io.StringIO(newline="")
    csv.writer(buffer, delimiter=delimiter, lineterminator="\r\n").writerows(rows if header else rows[1:])
    return buffer.getvalue().encode(encoding)


def dataset_table(world, document_id):
    [table] = [item for item in elements(world, document_id, "table")
               if item.extension and item.extension.data.get("representation") == "dataset"]
    return table


def run_query(world, table, sql):
    runner = Runner(world)
    called = runner.call("query", {"tables": [{"alias": "t1", "target": element_ref(table).to_contract()}],
                                   "sql": sql, "interpretation": "test"})
    assert called.result.outcome == ToolOutcome.OK, called.result.error
    return called


@pytest.mark.parametrize("name,delimiter,encoding", [
    ("a.csv", ",", "utf-8"), ("b.csv", ",", "cp949"), ("c.csv", ";", "utf-16"), ("d.tsv", "\t", "cp949"),
    ("e.csv", "\t", "utf-8"), ("f.tsv", "|", "utf-8"), ("g.csv", ",", "utf-8-sig"),
])
def test_csv_and_tsv_become_a_dataset_whatever_their_delimiter_and_encoding(world, name, delimiter, encoding):
    data = delimited(CSV_ROWS, delimiter, encoding)
    if encoding == "utf-16":
        data = b"\xff\xfe" + delimited(CSV_ROWS, delimiter, "utf-16-le")
    # nobody can tell from the values that the first row names the columns: the uploader says so
    reading = {"header": "first_row", "delimiter": delimiter}
    document_id = world.upload(data, name=name, source_reading=reading).document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    table = dataset_table(world, document_id)
    dataset = world.stores.table_datasets.get(table.extension.data["dataset_id"])
    assert dataset.status == "ready" and dataset.row_count == 3
    assert [column.name for column in dataset.columns][:2] == ["부서", "품목"]
    total = run_query(world, table, 'select sum("금액(원)") as total from t1 where "부서" = \'영업\'')
    assert total.items[0].evidence.values[0].value == 1300  # "1,200" is a number as the other tables' are
    assert applied(world, document_id)["value"]
    assert applied(world, document_id, "header") == {"value": "first_row", "basis": "declared"}
    [location] = table.source_locations
    assert location.unit_kind.value == "whole_file" and location.a1_range == "A1:D4"  # rows and columns of the file


def test_a_quoted_field_keeps_its_delimiter_quotes_and_line_breaks(world):
    rows = [["이름", "비고"], ["김", 'a,b "인용" 끝'], ["이", "첫 줄\n둘째 줄"]]
    document_id = world.upload(delimited(rows), name="q.csv").document_id
    world.run()
    table = dataset_table(world, document_id)
    datasets = world.agent.deps.datasets
    cells = datasets.cells(element_ref(table), table, datasets.dataset(table))
    assert [cells[(1, 1)], cells[(2, 1)]] == ['a,b "인용" 끝', "첫 줄\n둘째 줄"]


def test_a_csv_without_a_header_or_with_uneven_rows_still_becomes_a_table_and_says_so(world, tmp_path: Path):
    numbers = [["1", "2", "3"], ["4", "5", "6"], ["7", "8", "9"]]
    document_id = world.upload(delimited(numbers), name="n.csv").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert dataset_table(world, document_id).extension.data["representation"] == "dataset"
    uneven = [["a", "b", "c"], ["1", "2", "3"], ["4", "5"], ["6", "7", "8", "9"]]
    path = tmp_path / "u.csv"
    path.write_bytes(delimited(uneven))
    content = read_local(path, DocumentFormat.CSV)
    assert any("열 수" in item for item in content.notes["limitations"])
    [table] = content.elements
    assert table["content"]["html"].count("<tr>") == 4 and table["content"]["html"].count("<td></td>") >= 1
    document_id = world.upload(path.read_bytes(), name="u.csv").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"


def test_the_reader_marks_no_header_and_no_row_is_ever_dropped_for_one(tmp_path: Path):
    """Whether a first row names the columns or is data cannot be told from the values: the table analysis infers it
    and says so; the reader never does, so `서울,미정` / `부산,100` keeps both rows as rows."""
    path = tmp_path / "h.csv"
    for rows in ([["부서", "금액"], ["영업", "10"], ["개발", "20"]], [["서울", "미정"], ["부산", "100"], ["대구", "200"]],
                 [["서울", "강남"], ["부산", "해운대"]], [["2026", "10"], ["2027", "20"]]):
        path.write_bytes(delimited(rows))
        html = read_local(path, DocumentFormat.CSV).elements[0]["content"]["html"]
        assert "<th" not in html and html.count("<tr>") == len(rows)
        assert all(cell in html for row in rows for cell in row)


def test_a_comma_file_whose_fields_hold_semicolons_stays_a_comma_file(world, tmp_path: Path):
    rows = [["id", "tag;group;type"], ["1", "a;b;c"], ["2", "d;e;f"]]
    path = tmp_path / "s.csv"
    path.write_bytes(delimited(rows))
    content = read_local(path, DocumentFormat.CSV)
    assert tuple(content.notes["source_reading"]["delimiter"].values()) == (",", "extension")
    assert content.elements[0]["content"]["html"].count("<td>") == 6 and "limitations" not in content.notes
    document_id = world.upload(path.read_bytes(), name="s.csv").document_id
    world.run()
    table = dataset_table(world, document_id)
    datasets = world.agent.deps.datasets
    cells = datasets.cells(element_ref(table), table, datasets.dataset(table))
    assert [cells[key] for key in sorted(cells)] == ["id", "tag;group;type", "1", "a;b;c", "2", "d;e;f"]


def test_another_delimiter_is_never_taken_from_what_the_file_could_be_split_by(world, tmp_path: Path):
    from indexer.contract.documents import SourceReading
    from indexer.ingestion.failures import DocumentFailed
    rows = [["부서", "품목", "금액"], ["영업", "장비", "100"], ["개발", "교육", "300"]]
    path = tmp_path / "x.csv"
    path.write_bytes(delimited(rows, ";"))  # a semicolon file named .csv: nothing in it vouches for the semicolon
    with pytest.raises(DocumentFailed):
        read_local(path, DocumentFormat.CSV)
    content = read_local(path, DocumentFormat.CSV, SourceReading(delimiter=";"))  # the uploader says so
    assert tuple(content.notes["source_reading"]["delimiter"].values()) == (";", "declared")
    assert content.elements[0]["content"]["html"].count("<td>") == 9  # three columns, not one


def test_a_delimiter_that_cannot_be_decided_stops_the_document_instead_of_publishing_a_guessed_table(world, tmp_path):
    from indexer.ingestion.failures import DocumentFailed
    path = tmp_path / "y.csv"
    path.write_bytes(b"a;b|c\nd;e|f\n")  # no delimiter of the file's own, two others fit equally
    with pytest.raises(DocumentFailed) as failure:
        read_local(path, DocumentFormat.CSV)
    assert "구분자를 확정할 수 없습니다" in failure.value.error.message
    document_id = world.upload(path.read_bytes(), name="y.csv").document_id
    world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and "구분자를 확정할 수 없습니다" in state.failure.error.message
    assert not elements(world, document_id)  # nothing was published


def test_a_large_csv_is_read_headerless_with_technical_column_names_and_every_record(world, small_limits):
    for name, rows in (("text.csv", [["서울", "강남"], ["부산", "해운대"]] * 150),
                       ("numbers.csv", [[str(index + 1), str(index * 3 + 7)] for index in range(300)]),
                       ("named.csv", [["이름", "구분"]] + [[f"사람{index}", "가" if index % 2 else "나"] for index in range(300)])):
        document_id = world.upload(delimited(rows), name=name).document_id
        world.run()
        assert world.phase(document_id) == "basic_published"
        table = dataset_table(world, document_id)
        dataset = world.stores.table_datasets.get(table.extension.data["dataset_id"])
        assert [column.name for column in dataset.columns] == ["열1", "열2"]  # technical, not made up from a guess
        assert dataset.row_count == len(rows)  # the first record is data like the others
        assert (dataset.structure_state, dataset.header_source) == ("unresolved", "none")
        counted = run_query(world, table, "select count(*) as n from t1")
        assert counted.result.output["rows"][0][0]["raw"] == str(len(rows))
        datasets = world.agent.deps.datasets
        cells = datasets.cells(element_ref(table), table, dataset)
        assert [cells[(0, 0)], cells[(0, 1)]] == rows[0]  # table row 0 is the file's first record


def test_a_small_csv_of_text_keeps_every_row_in_its_table(world):
    document_id = world.upload(delimited([["서울", "강남"], ["부산", "해운대"]]), name="c.csv").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    table = dataset_table(world, document_id)
    datasets = world.agent.deps.datasets
    cells = datasets.cells(element_ref(table), table, datasets.dataset(table))
    assert [cells[key] for key in sorted(cells)] == ["서울", "강남", "부산", "해운대"]  # the first row is data


@pytest.mark.parametrize("header", [None, "first_row"])
def test_a_csv_has_the_same_structure_whether_it_is_read_directly_or_as_a_stream(world, monkeypatch, header):
    """Large is a way of storing and reading, never another meaning: a CSV that looks like a cross table to the
    analysis of document tables is records in both, with the same columns, state and answers."""
    rows = [["구분", "2022", "2023"]] + [[f"항목{index}", str(index), str(index * 2)] for index in range(80)]
    reading = {"header": header} if header else None

    def structure(name):
        document_id = world.upload(delimited(rows), name=name, source_reading=reading,
                                   allow_duplicate=True).document_id
        world.run()
        assert world.phase(document_id) == "basic_published"
        table = dataset_table(world, document_id)
        dataset = world.stores.table_datasets.get(table.extension.data["dataset_id"])
        total = run_query(world, table, 'select count(*) as n from t1').result.output["rows"][0][0]["raw"]
        return (dataset.shape, dataset.layout, dataset.structure_state, dataset.header_source, dataset.row_count,
                [column.name for column in dataset.columns], total)

    direct = structure("direct.csv")
    monkeypatch.setattr("indexer.office_inspection.NATIVE_SHEET_LIMITS",
                        SheetLimits(rows=50, columns=100, cells=2000, cell_elements=100_000))
    assert structure("streamed.csv") == direct
    assert direct[0:2] == ("records", "records")


def large_csv(rows: int, *, uneven: bool = False) -> bytes:
    body = [["학생번호", "학과", "학년", "평점", "입학일", "장학금(천원)"]]
    for index in range(rows):
        row = [str(20260000 + index), ["국문", "영문", "수학", "물리"][index % 4], str(index % 4 + 1),
               f"{2.5 + index % 20 / 10:.1f}", f"2024-03-{1 + index % 28:02d}", str(100 * (index % 5))]
        body.append(row[:-1] if uneven and index == 7 else row)
    return delimited(body, encoding="cp949")


@pytest.fixture
def small_limits(monkeypatch):
    monkeypatch.setattr("indexer.office_inspection.NATIVE_SHEET_LIMITS",
                        SheetLimits(rows=50, columns=100, cells=2000, cell_elements=100_000))


def test_a_large_csv_is_read_as_a_stream_into_a_dataset_with_a_sampled_assessment(world, small_limits, tmp_path):
    path = tmp_path / "big.csv"
    path.write_bytes(large_csv(300))
    content = read_local(path, DocumentFormat.CSV)
    [streamed] = content.elements
    assert streamed["_xlsx_region"]["stream"]["format"] == "csv" and streamed["content"]["html"].count("<tr>") == 20  # sample rows only: there is no header row
    assert streamed["source_location"] == {"kind": "csv_range", "sheet": None, "start": "A1", "end": "F301"}
    assert content.notes["partial_whole_file"] and content.notes["source_reading"]["text_encoding"]["value"] == "CP949(EUC-KR)"
    document_id = world.upload(large_csv(300), name="big.csv").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    table = dataset_table(world, document_id)
    dataset = world.stores.table_datasets.get(table.extension.data["dataset_id"])
    assert dataset.status == "ready" and dataset.row_count == 301  # the header line is a record like the others
    assert (dataset.structure_state, dataset.header_source) == ("unresolved", "none")
    assert [column.name for column in dataset.columns] == [f"열{number}" for number in range(1, 7)]
    groups = run_query(world, table, 'select "열2", count(*) as n from t1 group by "열2" order by "열2"')
    assert sorted(row[1]["raw"] for row in groups.result.output["rows"]) == ["1", "75", "75", "75", "75"]
    state = world.ingestion.security.state(document_id)
    assert state.assessment_coverage.state == "partial"  # a sample of the records only, as a streamed sheet
    assert table.source_locations[0].a1_range == "A1:F301" and table.source_locations[0].unit_kind.value == "whole_file"


def test_a_large_csv_that_is_not_a_uniform_data_table_fails_with_its_reason(world, small_limits):
    document_id = world.upload(large_csv(300, uneven=True), name="uneven.csv").document_id
    world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and state.failure.reason == "extraction_limit_exceeded"
    assert state.failure.error.code == "NATIVE_TABLE_LIMIT" and "열 수" in state.failure.error.message
    assert NATIVE_SHEET_LIMITS.rows == 5000  # the monkeypatched limits are the test's alone


@pytest.mark.parametrize("large", [False, True])
def test_a_csv_is_assessed_like_the_other_tables_in_the_content_mode(world, small_limits, large):
    from tests.support.ingestion import use_mode
    use_mode(world.stores, "content")
    data = large_csv(300) if large else delimited(CSV_ROWS, encoding="cp949")
    document_id = world.upload(data, name="c.csv").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    state = world.ingestion.security.state(document_id)
    assert state.assessment_state == "succeeded" and state.approval_state == "not_required"
    # the content mode assesses the rows of a streamed table as the dataset writes them, so nothing stays unconfirmed
    assert state.assessment_coverage.state == "complete"


# --- TIFF --------------------------------------------------------------------------------------------------------


def tiff(shades, compression="raw", mode="L") -> bytes:
    pages = [Image.new(mode, (64, 48), shade if mode != "1" else (1 if shade > 127 else 0)) for shade in shades]
    buffer = io.BytesIO()
    pages[0].save(buffer, format="TIFF", save_all=True, append_images=pages[1:], compression=compression)
    return buffer.getvalue()


@pytest.fixture
def scans(request):
    return memory_world(request)


def test_each_page_of_a_tiff_is_a_source_unit_read_as_a_page_image_and_cited_by_its_number(scans):
    scans.parser.figures = {(10, 10, 10): "첫째 쪽 본문", (120, 120, 120): "둘째 쪽 본문", (230, 230, 230): "셋째 쪽 본문"}
    document_id = scans.upload(tiff([10, 120, 230]), name="scan.tif").document_id
    scans.run()
    assert scans.phase(document_id) == "basic_published"
    units = scans.stores.documents.list_source_units(document_id)
    assert [(unit.unit_kind.value, unit.ordinal) for unit in units] == [("page", 1), ("page", 2), ("page", 3)]
    by_page = {element.source_locations[0].page_number: element.text for element in
               scans.stores.models.list_elements(document_id, 1).items if element.text}
    assert by_page == {1: "첫째 쪽 본문", 2: "둘째 쪽 본문", 3: "셋째 쪽 본문"}
    assert [held for kind, held in scans.parser.sent if kind == "png"] == [(10, 10, 10), (120, 120, 120),
                                                                            (230, 230, 230)]


@pytest.mark.parametrize("compression,mode", [("raw", "RGB"), ("tiff_lzw", "L"), ("packbits", "L"),
                                              ("tiff_adobe_deflate", "RGB"), ("jpeg", "RGB"), ("group4", "1")])
def test_the_usual_tiff_compressions_are_rendered_as_pages(tmp_path, compression, mode):
    from indexer.parsing.tiff_pages import page_count, page_png
    path = tmp_path / "s.tif"
    path.write_bytes(tiff([30, 200], compression, mode))
    assert page_count(path) == 2
    for page in (1, 2):
        with Image.open(io.BytesIO(page_png(path, page))) as image:
            assert image.format == "PNG" and image.size == (64, 48)


def test_a_page_that_cannot_be_rendered_fails_that_page_not_the_document(scans, monkeypatch):
    from indexer.parsing import tiff_pages
    real = tiff_pages.page_png

    def fails_on_two(path, page):
        if page == 2:
            raise tiff_pages.TiffPageError("이 쪽의 이미지를 읽을 수 없습니다.")
        return real(path, page)
    monkeypatch.setattr("indexer.ingestion.routes.layout.page_png", fails_on_two)
    scans.parser.figures = {(10, 10, 10): "첫째", (230, 230, 230): "셋째"}
    document_id = scans.upload(tiff([10, 120, 230]), name="scan.tiff").document_id
    scans.run()
    state = scans.stores.documents.get_processing_state(document_id)
    assert state.phase != "failed"
    pages = {element.source_locations[0].page_number for element in scans.stores.models.list_elements(
        document_id, 1).items if element.text}
    assert pages == {1, 3}  # page 2 stays unread and visible as such


def unsupported_page(number: int, shades=(10, 200, 90), data: bytes | None = None) -> bytes:
    """A multi-page TIFF whose page `number` declares a compression nothing here decodes (JPEG 2000 in TIFF)."""
    import struct
    data = bytearray(data if data is not None else tiff(shades))
    order = "<" if data[:2] == b"II" else ">"
    offset = struct.unpack(order + "I", data[4:8])[0]
    for _ in range(number - 1):  # follow the chain to that page's directory
        count = struct.unpack(order + "H", data[offset:offset + 2])[0]
        offset = struct.unpack(order + "I", data[offset + 2 + 12 * count:offset + 6 + 12 * count])[0]
    count = struct.unpack(order + "H", data[offset:offset + 2])[0]
    for index in range(count):
        entry = offset + 2 + 12 * index
        if struct.unpack(order + "H", data[entry:entry + 2])[0] == 259:  # Compression
            data[entry + 8:entry + 10] = struct.pack(order + "H", 34712)
    return bytes(data)


@pytest.mark.parametrize("bad", [1, 2, 3])
def test_any_one_undecodable_page_fails_that_page_only_whichever_it_is(tmp_path, bad):
    """The first page too: each page is opened through its own directory, never through the real first one."""
    from indexer.parsing.tiff_pages import TiffPageError, page_count, page_png
    path = tmp_path / "s.tif"
    path.write_bytes(unsupported_page(bad))
    assert page_count(path) == 3  # the directories are counted, no page is set up
    for page in (1, 2, 3):
        if page == bad:
            with pytest.raises(TiffPageError):  # a decoder's KeyError is that page's error, not a crash
                page_png(path, page)
        else:
            with Image.open(io.BytesIO(page_png(path, page))) as image:
                assert image.format == "PNG"
                assert image.getpixel((0, 0))[0] == {1: 10, 2: 200, 3: 90}[page]


def patterned(mode: str, seed: int) -> Image.Image:
    """An image whose every pixel differs from its neighbours', so a page decoded from another page's strips or with
    another page's directory cannot match it by chance."""
    image = Image.new(mode, (64, 48))
    pixel = {"L": lambda x, y: (x * 7 + y * 13 + seed * 31) % 256,
             "RGB": lambda x, y: ((x * 7 + seed * 31) % 256, (y * 13 + seed * 17) % 256, (x * y + seed) % 256),
             "1": lambda x, y: (x // 3 + y // 2 + seed) % 2}[mode]
    image.putdata([pixel(x, y) for y in range(48) for x in range(64)])
    return image


@pytest.mark.parametrize("compression,mode", [("tiff_lzw", "L"), ("packbits", "L"), ("tiff_adobe_deflate", "RGB"),
                                              ("group4", "1"), ("raw", "RGB")])
@pytest.mark.parametrize("bad", [1, 2])
def test_the_later_compressed_pages_of_a_tiff_whose_other_page_is_undecodable_match_their_pixels(tmp_path, compression,
                                                                                                 mode, bad):
    """Not a stand-in: each readable page is the page itself, decoded from its own strips with its own compression —
    also when it is the page after an undecodable first one."""
    from indexer.parsing.tiff_pages import TiffPageError, page_png
    originals = [patterned(mode, seed) for seed in (1, 2, 3)]
    buffer = io.BytesIO()
    originals[0].save(buffer, format="TIFF", save_all=True, append_images=originals[1:], compression=compression)
    path = tmp_path / "s.tif"
    path.write_bytes(unsupported_page(bad, data=buffer.getvalue()))
    for number, original in enumerate(originals, start=1):
        if number == bad:
            with pytest.raises(TiffPageError):
                page_png(path, number)
            continue
        with Image.open(io.BytesIO(page_png(path, number))) as image:
            assert image.convert("RGB").tobytes() == original.convert("RGB").tobytes(), (number, compression)


def test_each_page_is_the_page_asked_for_and_the_source_file_is_not_changed(tmp_path):
    from indexer.parsing.tiff_pages import page_png
    path = tmp_path / "s.tif"
    path.write_bytes(tiff([10, 120, 230]))
    before = path.read_bytes()
    shades = []
    for page in (3, 1, 2):
        with Image.open(io.BytesIO(page_png(path, page))) as image:
            shades.append(image.getpixel((0, 0))[0])
    assert shades == [230, 10, 120] and path.read_bytes() == before


def test_a_tiff_with_one_undecodable_page_is_published_with_the_others_read(scans):
    for bad, readable in ((1, {2, 3}), (2, {1, 3}), (3, {1, 2})):
        scans.parser.figures = {(10, 10, 10): "첫째", (200, 200, 200): "둘째", (90, 90, 90): "셋째"}
        document_id = scans.upload(unsupported_page(bad), name=f"mixed{bad}.tif", allow_duplicate=True).document_id
        scans.run()
        assert scans.phase(document_id) != "failed"
        assert [unit.ordinal for unit in scans.stores.documents.list_source_units(document_id)] == [1, 2, 3]
        pages = {element.source_locations[0].page_number for element in scans.stores.models.list_elements(
            document_id, 1).items if element.text}
        assert pages == readable


def test_the_page_list_is_read_from_the_directory_chain_of_classic_and_big_tiff_and_a_broken_chain_is_refused(tmp_path):
    from indexer.parsing.tiff_pages import TiffError, page_count
    pages = [Image.new("L", (8, 8), shade) for shade in (10, 200, 90, 40)]
    for big in (False, True):
        buffer = io.BytesIO()
        pages[0].save(buffer, format="TIFF", save_all=True, append_images=pages[1:], big_tiff=big)
        path = tmp_path / f"{big}.tif"
        path.write_bytes(buffer.getvalue())
        assert page_count(path) == 4
        data = buffer.getvalue()
        path.write_bytes(data[:-3])  # the tail of the file is cut, the directory chain is whole: so is the list
        assert page_count(path) == 4
        path.write_bytes(data[:len(data) // 2])  # directories are cut: the list itself is broken
        with pytest.raises(TiffError):
            page_count(path)
    broken = tmp_path / "loop.tif"
    broken.write_bytes(b"II*\x00\x08\x00\x00\x00" + b"\x00\x00" + b"\x08\x00\x00\x00")  # a directory that points to itself
    with pytest.raises(TiffError):
        page_count(broken)


def test_a_file_that_is_not_a_tiff_is_refused_and_a_broken_one_fails_inspection(scans):
    with pytest.raises(IngestionError) as error:
        scans.upload(b"%PDF-1.4", name="notatiff.tif")
    assert error.value.code == "INVALID_FORMAT"
    document_id = scans.upload(b"II*\x00" + b"\x00" * 64, name="broken.tif").document_id  # the signature only
    scans.run()
    state = scans.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and state.failure.error.code == "INVALID_DOCUMENT"


def test_the_formats_that_were_processed_before_are_unchanged(world):
    document_id = world.upload("# 제목\n\n첫 문단".encode(), name="note.md").document_id
    world.run()
    assert [element.text for element in elements(world, document_id)] == ["제목", "첫 문단"]
    assert applied(world, document_id)["value"] == "UTF-8"
    assert ElementType.TABLE not in {element.element_type for element in elements(world, document_id)}


def test_text_with_private_use_or_control_characters_is_still_accepted_as_utf8(world):
    data = "공문\ue000 기호 \x1b[0m 끝\n".encode("utf-8")  # as before the encoding check, valid UTF-8 is text
    document_id = world.upload(data, name="pua.txt").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert applied(world, document_id)["value"] == "UTF-8"
