"""`DatasetStore.execute` review findings (contract 6.5, 1.2 `CheckedRange`) on memory and PostgreSQL stores,
through the real XLSX ingestion path:
- R07: numeric filters, groups, distributions and sorts compare values only on one unit basis (mixed units fail
  `UNIT_MISMATCH`, an unconfirmed unit mixed with another fails `QUERY_AMBIGUOUS`, a uniformly unconfirmed
  column is compared with the `unconfirmed_unit` warning), and both stores key numbers numerically.
- R09: `checked_ranges` records the rows the conditions and the operation read, apart from the matched rows in
  `source_ranges`."""
import io
import zipfile

import pytest
from indexer.contract.query import QueryPlan
from indexer.element_types.bundle import element_ref
from indexer.store.errors import StoreError
from openpyxl import Workbook
from openpyxl.worksheet.table import Table

from tests.support.contract_suite import implementations
from tests.support.ingestion import context
from tests.support.search import search_world

world = implementations(memory=lambda request: search_world(request, "memory"),
                        postgres=lambda request: search_world(request, "postgres"))

# 금액(원): row 1 is a percent cell (100 %), the others are 원. 코드: no header unit (unconfirmed); row 1 is
# stored as `1.0` (same number as row 0's `1`). 혼합: an unconfirmed 100 and a percent 100. 단가(원): all 원.
ROWS = [["부서", "금액(원)", "코드", "혼합", "단가(원)"],
        ["영업", 100, 1, 100, 10],
        ["영업", 100, 1, 100, 20],
        ["개발", 300, 2.5, 7, 30],
        ["지원", 50, 3, 8, 40],
        ["지원", 70, 4, 9, 50]]


def xlsx_bytes() -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "검토"
    for row in ROWS:
        sheet.append(row)
    sheet["B3"].number_format = "0%"
    sheet["D3"].number_format = "0%"
    sheet.add_table(Table(displayName="Review", ref="A1:E6"))
    buffer = io.BytesIO()
    book.save(buffer)
    source, patched = zipfile.ZipFile(buffer), io.BytesIO()
    with zipfile.ZipFile(patched, "w") as target:  # openpyxl writes 1.0 as `1`; keep the source text `1.0`
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b'r="C3" t="n"><v>1</v>', b'r="C3" t="n"><v>1.0</v>')
            target.writestr(info, data)
    return patched.getvalue()


@pytest.fixture
def loaded(world):
    document_id = world.upload(xlsx_bytes(), name="review.xlsx").document_id
    world.run()
    tables = world.stores.models.list_elements(document_id, 1, element_type="table").items
    [table] = [item for item in tables if item.extension and item.extension.data.get("representation") == "dataset"]
    rows = world.stores.datasets.list_rows(table.extension.data["dataset_id"])
    assert (rows[1].values[1].unit, rows[1].values[2].value, rows[0].values[2].unit_state) == ("%", 1, "unconfirmed")
    assert str(rows[1].values[2].value) == "1.0" and str(rows[0].values[2].value) == "1"
    return world, element_ref(table), world.ingestion.search.capture_snapshot(context())


def run(loaded, **plan):
    world, target, snapshot = loaded
    return world.stores.datasets.execute(snapshot.snapshot_id, QueryPlan.model_validate(
        {"target": target.to_contract(), **plan}))


def fails(loaded, code, **plan):
    with pytest.raises(StoreError) as caught:
        run(loaded, **plan)
    assert caught.value.code == code


def col(name):
    return {"column_name": name}


def number(value, **unit):
    return {"raw": str(value), "value": str(value), "value_type": "integer", **unit}


def where(name, operator, value):
    return [{"column": col(name), "operator": operator, "value": value, "blanks": "exclude"}]


# --- R07 --------------------------------------------------------------------------------------------------------


def test_numeric_filters_compare_on_one_unit_basis(loaded):
    fails(loaded, "UNIT_MISMATCH", operation="count", filters=where("금액(원)", "eq", number(100)))  # 원 and %
    fails(loaded, "QUERY_AMBIGUOUS", operation="count", filters=where("혼합", "eq", number(100)))  # ? and %
    fails(loaded, "UNIT_MISMATCH", operation="count",
          filters=where("단가(원)", "gte", number(20, unit="%", unit_state="confirmed")))
    fails(loaded, "QUERY_AMBIGUOUS", operation="count",
          filters=where("코드", "gte", number(2, unit="원", unit_state="confirmed")))
    same = run(loaded, operation="count", filters=where("단가(원)", "gte", number(20, unit="원",
                                                                                unit_state="confirmed")))
    plain = run(loaded, operation="count", filters=where("단가(원)", "gte", number(20)))
    assert same.value.value == plain.value.value == 4 and not plain.warnings
    unknown = run(loaded, operation="count", filters=where("코드", "eq", number(1)))
    assert unknown.value.value == 2 and unknown.warnings == ["unconfirmed_unit"]
    text = run(loaded, operation="count", filters=where("금액(원)", "eq", {"raw": "x", "value": "x",
                                                                          "value_type": "text"}))
    assert text.value.value == 0  # a text operand does not compare numbers: no unit dependency


def test_groups_distributions_and_sorts_need_one_unit_basis(loaded):
    fails(loaded, "UNIT_MISMATCH", operation="count", group_by=col("금액(원)"))
    fails(loaded, "QUERY_AMBIGUOUS", operation="count", group_by=col("혼합"))
    fails(loaded, "UNIT_MISMATCH", operation="distribution", column=col("금액(원)"))
    fails(loaded, "QUERY_AMBIGUOUS", operation="distribution", column=col("혼합"))
    fails(loaded, "UNIT_MISMATCH", operation="rows", sort=[{"column": col("금액(원)"), "direction": "asc"}])
    fails(loaded, "QUERY_AMBIGUOUS", operation="rows", sort=[{"column": col("혼합"), "direction": "desc"}])
    narrowed = run(loaded, operation="count", group_by=col("금액(원)"), filters=where("부서", "ne", {
        "raw": "영업", "value": "영업", "value_type": "text"}))  # only 원 values remain in the groups
    assert {group.key.value: group.row_count for group in narrowed.groups} == {300: 1, 50: 1, 70: 1}
    assert not narrowed.warnings


def test_numbers_group_and_sort_numerically_on_both_stores(loaded):
    groups = run(loaded, operation="count", group_by=col("코드"))
    assert sorted((group.key.value, group.row_count) for group in groups.groups) == [
        (1, 2), (2.5, 1), (3, 1), (4, 1)]
    assert groups.warnings == ["unconfirmed_unit"]
    buckets = run(loaded, operation="distribution", column=col("코드"))
    assert sorted((bucket.value.value, bucket.count) for bucket in buckets.buckets) == [
        (1, 2), (2.5, 1), (3, 1), (4, 1)]
    for direction, expected in (("asc", [0, 1, 2, 3, 4]), ("desc", [4, 3, 2, 0, 1])):
        page = run(loaded, operation="rows", sort=[{"column": col("코드"), "direction": direction}])
        assert [row.row_index for row in page.rows] == expected  # 1 and 1.0 tie: row order
        assert page.warnings == ["unconfirmed_unit"]


# --- R09 --------------------------------------------------------------------------------------------------------


def _span(ranges):
    return [(item.range.row_range.start_row, item.range.row_range.end_row) for item in ranges]


def test_checked_ranges_cover_every_row_the_conditions_read(loaded):
    none = run(loaded, operation="count", filters=where("부서", "eq", {"raw": "없음", "value": "없음",
                                                                     "value_type": "text"}))
    assert none.value.value == 0 and none.source_ranges == [] and _span(none.checked_ranges) == [(0, 4)]
    one = run(loaded, operation="sum", column=col("단가(원)"), filters=where("부서", "eq", {
        "raw": "개발", "value": "개발", "value_type": "text"}))
    assert one.value.value == 30
    assert _span(one.source_ranges) == [(2, 2)] and _span(one.checked_ranges) == [(0, 4)]
    everything = run(loaded, operation="count")
    assert _span(everything.source_ranges) == _span(everything.checked_ranges) == [(0, 4)]
