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
    job = next(job for job in world.stores.jobs.list_for_document(document_id) if job.job.job_kind.value == "extract")
    return job.result or {}


# --- text encodings -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,data,label", [
    ("a.txt", TEXT.encode("cp949"), "CP949(EUC-KR)"),
    ("b.md", TEXT.encode("euc-kr", errors="ignore"), "CP949(EUC-KR)"),
    ("c.txt", b"\xff\xfe" + TEXT.encode("utf-16-le"), "UTF-16LE BOM"),
    ("d.md", TEXT.encode("utf-16-be"), "UTF-16BE"),
    ("e.txt", b"\xef\xbb\xbf" + TEXT.encode("utf-8"), "UTF-8 BOM"),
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
    assert extract_result(world, document_id)["source_encoding"] == label  # recorded; the source is unchanged
    stored = world.stores.objects  # the original bytes are what was uploaded, whatever the encoding
    kept = [stored.local_path(key).read_bytes() for key in stored.list_keys("documents")
            if stored.local_path(key).is_file()]
    assert data in kept
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(ranked(snapshot, "연구비는 별도"))
    assert response.hits.items and response.hits.items[0].element_ref.document_id == document_id


def test_text_whose_encoding_is_not_certain_is_refused_with_what_to_do_and_nothing_is_stored(world):
    for data in ("テキスト 文書\n".encode("shift_jis"), "caf\xe9 cr\xe8me\n".encode("latin-1"), b"\x00\x01\x02 bin"):
        for name in ("a.txt", "a.md", "a.csv", "a.tsv"):
            with pytest.raises(IngestionError) as error:
                world.upload(data, name=name)
            assert error.value.code == "INVALID_FORMAT"
    with pytest.raises(IngestionError) as error:
        world.upload("テキスト 文書\n".encode("shift_jis"), name="a.txt")
    assert "UTF-8" in error.value.error.message  # the action
    assert world.stores.objects.list_keys("documents") == []


def test_a_text_that_breaks_after_the_probe_fails_the_document_instead_of_storing_garbled_letters(world):
    data = ("가나다라 " * 300_000).encode("utf-8") + b"\xff\xfe\xfd broken"  # the break is beyond the 1 MiB probe
    document_id = world.upload(data, name="late.txt").document_id
    world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and state.failure.error.code == "INVALID_FORMAT"
    assert "UTF-8" in state.failure.error.message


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
    document_id = world.upload(data, name=name).document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    table = dataset_table(world, document_id)
    dataset = world.stores.table_datasets.get(table.extension.data["dataset_id"])
    assert dataset.status == "ready" and dataset.row_count == 3
    assert [column.name for column in dataset.columns][:2] == ["부서", "품목"]
    total = run_query(world, table, 'select sum("금액(원)") as total from t1 where "부서" = \'영업\'')
    assert total.items[0].evidence.values[0].value == 1300  # "1,200" is a number as the other tables' are
    assert extract_result(world, document_id)["source_encoding"]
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


def test_a_header_is_found_only_when_the_first_row_reads_as_one(tmp_path: Path):
    path = tmp_path / "h.csv"
    path.write_bytes(delimited([["부서", "금액"], ["영업", "10"]]))
    assert "<th scope=\"col\">부서</th>" in read_local(path, DocumentFormat.CSV).elements[0]["content"]["html"]
    path.write_bytes(delimited([["2026", "10"], ["2027", "20"]]))
    assert "<th" not in read_local(path, DocumentFormat.CSV).elements[0]["content"]["html"]
    path.write_bytes(delimited([["a", "a"], ["1", "2"]]))  # a repeated name is not a header
    assert "<th" not in read_local(path, DocumentFormat.CSV).elements[0]["content"]["html"]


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
    assert streamed["_xlsx_region"]["stream"]["format"] == "csv" and streamed["content"]["html"].count("<tr>") == 21
    assert streamed["source_location"] == {"kind": "csv_range", "sheet": None, "start": "A1", "end": "F301"}
    assert content.notes["partial_whole_file"] and content.notes["source_encoding"] == "CP949(EUC-KR)"
    document_id = world.upload(large_csv(300), name="big.csv").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    table = dataset_table(world, document_id)
    dataset = world.stores.table_datasets.get(table.extension.data["dataset_id"])
    assert dataset.status == "ready" and dataset.row_count == 300 and dataset.structure_state == "source"
    columns = {column.name: column for column in dataset.columns}
    assert columns["학과"].sql_type == "VARCHAR" and columns["입학일"].sql_type == "DATE"
    assert columns["평점"].sql_type == "DECIMAL(38,1)" and (columns["장학금(천원)"].unit, columns["장학금(천원)"].scale) == (
        "원", 1000)
    groups = run_query(world, table, 'select "학과", count(*) as n from t1 group by "학과" order by "학과"')
    assert sorted(row[1]["raw"] for row in groups.result.output["rows"]) == ["75", "75", "75", "75"]
    state = world.ingestion.security.state(document_id)
    assert state.assessment_coverage.state == "partial"  # the header and a sample only, as a streamed sheet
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
    assert extract_result(world, document_id)["source_encoding"] == "UTF-8"
    assert ElementType.TABLE not in {element.element_type for element in elements(world, document_id)}


def test_text_with_private_use_or_control_characters_is_still_accepted_as_utf8(world):
    data = "공문\ue000 기호 \x1b[0m 끝\n".encode("utf-8")  # as before the encoding check, valid UTF-8 is text
    document_id = world.upload(data, name="pua.txt").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert extract_result(world, document_id)["source_encoding"] == "UTF-8"
