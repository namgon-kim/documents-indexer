"""XLSX sheets beyond the direct-extraction limits (design T4, 4.3): a uniform data sheet is read as a stream
and loaded into a dataset without the workbook loader, the other sheets still go through direct extraction, and
a large sheet that is not a uniform data sheet fails with its reason — through the real ingestion path on memory
and PostgreSQL stores."""
import io
import json
from datetime import date
from pathlib import Path

import duckdb
import pytest
from indexer.contract.documents import DocumentFormat
from indexer.ingestion.routes.local import read_local
from indexer.office_inspection import NATIVE_SHEET_LIMITS
from openpyxl import Workbook, load_workbook

from tests.support.contract_suite import implementations
from tests.support.search import search_world

world = implementations(memory=lambda request: search_world(request, "memory"),
                        postgres=lambda request: search_world(request, "postgres"))

ROWS = NATIVE_SHEET_LIMITS.rows + 1000
DEPARTMENTS = ["국문", "영문", "수학", "물리"]


def large_workbook(*, merged: bool = False, notes: bool = True) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "학생"
    sheet.append(["학생번호", "학과", "학년", "평점", "입학일", "장학금(천원)"])
    for index in range(ROWS):
        if index == 10:
            sheet.append([])  # an empty row inside the data is skipped, the next keeps its sheet row
        sheet.append([20260000 + index, DEPARTMENTS[index % 4], index % 4 + 1, round(2.5 + index % 20 / 10, 1),
                      date(2024, 3, 1 + index % 28), 100 * (index % 5)])
    sheet.row_dimensions[5].hidden = True
    if merged:
        sheet.merge_cells("A3:B3")
    if notes:
        extra = book.create_sheet("설명")
        extra["A1"] = "항목"
        extra["B1"] = "설명"
        extra["A2"] = "평점"
        extra["B2"] = "4.5 만점"
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_local_read_streams_the_large_sheet_and_extracts_the_others(tmp_path: Path):
    path = tmp_path / "big.xlsx"
    path.write_bytes(large_workbook())
    content = read_local(path, DocumentFormat.XLSX)
    assert content.notes["partial_sheets"] == ["학생"]
    [streamed] = [item for item in content.elements if "stream" in (item.get("_xlsx_region") or {})]
    region = streamed["_xlsx_region"]
    assert (region["start"], region["end"], region["stream"]["sheet"]["row_count"]) == ("A1", f"F{ROWS + 2}", ROWS)
    assert [column["name"] for column in region["stream"]["columns"]][:2] == ["학생번호", "학과"]
    assert streamed["content"]["html"].count("<tr>") == 21  # header + sample rows, never the whole sheet
    assert len(json.dumps(content.to_json(), ensure_ascii=False)) < 200_000
    assert any(item.get("_xlsx_sheet") == "설명" for item in content.elements)  # direct extraction of the rest


@pytest.fixture
def loaded(world):
    document_id = world.upload(large_workbook(), name="students.xlsx").document_id
    world.run()
    tables = world.stores.models.list_elements(document_id, 1, element_type="table").items
    [table] = [item for item in tables if item.extension and f"{ROWS}행" in item.text]
    return world, document_id, table


def records(world, dataset):
    [file] = [file for file in dataset.files if file.layer == "records"]
    return duckdb.read_parquet(str(world.stores.objects.local_path(file.object_key)))


def test_large_data_sheet_is_published_as_a_dataset(loaded):
    world, document_id, table = loaded
    assert world.phase(document_id) == "basic_published"
    data = table.extension.data
    assert data["representation"] == "dataset"
    dataset = world.stores.table_datasets.get(data["dataset_id"])
    assert dataset.status == "ready" and dataset.row_count == ROWS and dataset.structure_state == "source"
    columns = {column.name: column for column in dataset.columns}
    assert (columns["장학금(천원)"].unit, columns["장학금(천원)"].scale) == ("원", 1000)
    assert columns["학과"].sql_type == "VARCHAR" and columns["입학일"].sql_type == "DATE"
    assert columns["평점"].sql_type == "DECIMAL(38,1)"
    rows = records(world, dataset)
    assert rows.query("rows", "select count(*) from rows").fetchall()[0][0] == ROWS
    first = rows.query("rows", "select _src_rows, _hidden from rows order by _row limit 11").fetchall()
    assert first[0][0] == [1] and first[10][0] == [12]  # grid rows: the empty sheet row 12 is skipped
    assert first[3][1]  # sheet row 5 is hidden
    groups = dict(rows.query("rows", "select c1, count(*) from rows group by c1").fetchall())
    assert groups == {name: ROWS // 4 for name in DEPARTMENTS}
    total = rows.query("rows", "select sum(c5) from rows").fetchall()[0][0]
    assert total == sum(100 * (index % 5) for index in range(ROWS))  # as written; the view applies 천원
    assert data["row_count"] == ROWS + 2 and f"{ROWS}행" in table.text
    # a large table keeps no row text: the values of its few-valued text columns make it findable by them
    assert "학과 값:" in table.text and all(name in table.text for name in DEPARTMENTS)
    summary = world.stores.table_datasets.generation(document_id, 1)
    assert summary.complete and summary.table_count == summary.ready_count >= 2
    # The dataset records the check items of every block of rows it stores (#61 review R08, R09); the document
    # itself is judged by what its elements hold — the large table's header and sample — so the rest of the sheet
    # stays unconfirmed without holding the publication (3.13 #51 `document` mode).
    from indexer.security.elements import TABLE_BLOCK_ROWS

    blocks = [item for item in data["check_items"] if item["evidence_kind"] == "table_value"]
    assert len(blocks) == -(-data["row_count"] // TABLE_BLOCK_ROWS)
    state = world.ingestion.security.state(document_id)
    assert state.assessment_state == "succeeded" and state.approval_state == "not_required"
    assert state.assessment_coverage.state == "partial"
    tables = world.stores.models.list_elements(document_id, 1, element_type="table").items
    assert any("평점" in item.text for item in tables if item.element_id != table.element_id)  # the other sheet


def test_large_sheet_that_is_not_uniform_fails_with_its_reason(world):
    document_id = world.upload(large_workbook(merged=True, notes=False), name="merged.xlsx").document_id
    world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and state.failure.reason == "extraction_limit_exceeded"
    assert state.failure.error.code == "NATIVE_TABLE_LIMIT" and "병합 셀" in state.failure.error.message


def test_package_without_the_streamed_sheet_still_reads(tmp_path: Path):
    from indexer.parsing.xlsx_stream import WorkbookStream, write_without_sheets

    path, copy = tmp_path / "big.xlsx", tmp_path / "rest.xlsx"
    path.write_bytes(large_workbook())
    with WorkbookStream(path) as book:
        target = book.sheets[0].target
    write_without_sheets(path, {target}, copy)
    book = load_workbook(copy)
    assert book.sheetnames == ["설명"] and book["설명"]["B2"].value == "4.5 만점"


def test_dataset_capabilities_follow_the_structure_state(loaded):
    from indexer.contract.capabilities import CapabilityState
    from indexer.contract.enums import ElementType
    from indexer.element_types import default_registry

    _, _, table = loaded
    bundle = default_registry()[ElementType.TABLE]
    assert table.extension.data["dataset_structure"] == "source"
    assert bundle.capabilities(table).operations["aggregate"].state == CapabilityState.AVAILABLE
    inferred = table.model_copy(update={"extension": table.extension.model_copy(update={
        "data": {**table.extension.data, "dataset_structure": "inferred"}})})
    aggregate = bundle.capabilities(inferred).operations["aggregate"]
    assert aggregate.state == CapabilityState.LIMITED and "structure_inferred" in aggregate.limitations
