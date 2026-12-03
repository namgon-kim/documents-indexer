"""`DatasetStore.execute` review findings (contract 6.5, 1.2 `CheckedRange`, 2.5.2 `CellRange`) on memory and
PostgreSQL stores, through the real XLSX ingestion path:
- R07: numeric filters, groups, distributions and sorts compare values only on one unit basis (mixed units fail
  `UNIT_MISMATCH`, an unconfirmed unit fails `QUERY_AMBIGUOUS` alone or mixed), and both stores key numbers
  numerically. Unitless columns (identifiers, calendar years: `unit_state = not_applicable`) compare normally.
- R09: `checked_ranges` records the cells the conditions and the operation read (filter columns over the rows
  in range, operation columns over the matched rows) and `source_ranges` the cells the result uses, in table
  coordinates (row 0 = the table's first sheet row, header included; not the dataset `row_index`)."""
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

# 금액(원): row 1 is a percent cell (100 %), the others are 원. 코드: no header unit and a non-integral value
# (unconfirmed). 혼합: an unconfirmed 100 and a percent 100. 단가(원): all 원. 연도: calendar years and 번호:
# integral identifiers (unitless); 번호 row 1 is stored as `1.0` (same number as row 0's `1`).
ROWS = [["부서", "금액(원)", "코드", "혼합", "단가(원)", "연도", "번호"],
        ["영업", 100, 1, 100, 10, 2024, 1],
        ["영업", 100, 1, 100, 20, 2024, 1],
        ["개발", 300, 2.5, 7, 30, 2025, 2],
        ["지원", 50, 3, 8, 40, 2025, 3],
        ["지원", 70, 4, 9, 50, 2026, 4]]


def xlsx_bytes() -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "검토"
    for row in ROWS:
        sheet.append(row)
    sheet["B3"].number_format = "0%"
    sheet["D3"].number_format = "0%"
    sheet.add_table(Table(displayName="Review", ref="A1:G6"))
    buffer = io.BytesIO()
    book.save(buffer)
    source, patched = zipfile.ZipFile(buffer), io.BytesIO()
    with zipfile.ZipFile(patched, "w") as target:  # openpyxl writes 1.0 as `1`; keep the source text `1.0`
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b'r="G3" t="n"><v>1</v>', b'r="G3" t="n"><v>1.0</v>')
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
    assert str(rows[1].values[6].value) == "1.0" and str(rows[0].values[6].value) == "1"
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


def test_loader_marks_integral_identifier_and_year_columns_unitless(loaded):
    world, target, _ = loaded
    dataset_id = world.stores.models.get_element(target.document_id, target.generation, target.element_id) \
        .extension.data["dataset_id"]
    columns = {column.name: column for column in world.stores.datasets.get_dataset(dataset_id).dataset.columns}
    assert (columns["번호"].is_identifier, columns["연도"].is_identifier, columns["코드"].is_identifier) == (
        True, False, False)  # 코드 holds 2.5: not an integral identifier, its unit stays unconfirmed
    rows = world.stores.datasets.list_rows(dataset_id)
    assert {row.values[5].unit_state for row in rows} == {row.values[6].unit_state for row in rows} == {
        "not_applicable"}
    assert {row.values[2].unit_state for row in rows} == {row.values[3].unit_state for row in rows} - {
        "confirmed"} == {"unconfirmed"}


def test_numeric_filters_compare_on_one_unit_basis(loaded):
    fails(loaded, "UNIT_MISMATCH", operation="count", filters=where("금액(원)", "eq", number(100)))  # 원 and %
    fails(loaded, "QUERY_AMBIGUOUS", operation="count", filters=where("혼합", "eq", number(100)))  # ? and %
    fails(loaded, "UNIT_MISMATCH", operation="count",
          filters=where("단가(원)", "gte", number(20, unit="%", unit_state="confirmed")))
    fails(loaded, "QUERY_AMBIGUOUS", operation="count",
          filters=where("코드", "gte", number(2, unit="원", unit_state="confirmed")))
    fails(loaded, "UNIT_MISMATCH", operation="count",
          filters=where("연도", "gte", number(2025, unit="원", unit_state="confirmed")))
    same = run(loaded, operation="count", filters=where("단가(원)", "gte", number(20, unit="원",
                                                                                unit_state="confirmed")))
    plain = run(loaded, operation="count", filters=where("단가(원)", "gte", number(20)))
    assert same.value.value == plain.value.value == 4 and not plain.warnings
    # 코드 states no unit: its numbers compare as written with a unitless operand (user decision 2026-12-03).
    codes = run(loaded, operation="count", filters=where("코드", "eq", number(1)))
    assert codes.value.value == 2 and not codes.warnings
    years = run(loaded, operation="count", filters=where("연도", "gte", number(2025)))
    assert years.value.value == 3 and not years.warnings
    kept = run(loaded, operation="count", filters=[{"column": col("코드"), "operator": "not_blank",
                                                    "blanks": "exclude"}])
    assert kept.value.value == 5  # blankness does not depend on the unit
    text = run(loaded, operation="count", filters=where("금액(원)", "eq", {"raw": "x", "value": "x",
                                                                          "value_type": "text"}))
    assert text.value.value == 0  # a text operand does not compare numbers: no unit dependency


def test_groups_distributions_and_sorts_need_one_unit_basis(loaded):
    for name, code in (("금액(원)", "UNIT_MISMATCH"), ("혼합", "QUERY_AMBIGUOUS")):  # unlike units in a column
        fails(loaded, code, operation="count", group_by=col(name))
        fails(loaded, code, operation="distribution", column=col(name))
        fails(loaded, code, operation="rows", sort=[{"column": col(name), "direction": "desc"}])
    # A column of numbers without a stated unit groups, buckets and sorts as written.
    codes = run(loaded, operation="count", group_by=col("코드"))
    assert {float(group.key.value): group.row_count for group in codes.groups} == {1: 2, 2.5: 1, 3: 1, 4: 1}
    assert not codes.warnings
    ordered = run(loaded, operation="rows", sort=[{"column": col("코드"), "direction": "desc"}])
    assert ordered.rows[0].source_row == 6
    narrowed = run(loaded, operation="count", group_by=col("금액(원)"), filters=where("부서", "ne", {
        "raw": "영업", "value": "영업", "value_type": "text"}))  # only 원 values remain in the groups
    assert {group.key.value: group.row_count for group in narrowed.groups} == {300: 1, 50: 1, 70: 1}
    assert not narrowed.warnings
    years = run(loaded, operation="sum", column=col("단가(원)"), group_by=col("연도"))
    assert {group.key.value: group.value.value for group in years.groups} == {2024: 30, 2025: 70, 2026: 50}
    assert not years.warnings and years.unit.unit == "원"


def test_numbers_group_and_sort_numerically_on_both_stores(loaded):
    groups = run(loaded, operation="count", group_by=col("번호"))
    assert sorted((group.key.value, group.row_count) for group in groups.groups) == [(1, 2), (2, 1), (3, 1), (4, 1)]
    buckets = run(loaded, operation="distribution", column=col("번호"))
    assert sorted((bucket.value.value, bucket.count) for bucket in buckets.buckets) == [
        (1, 2), (2, 1), (3, 1), (4, 1)]
    assert not groups.warnings and not buckets.warnings
    for direction, expected in (("asc", [0, 1, 2, 3, 4]), ("desc", [4, 3, 2, 0, 1])):
        page = run(loaded, operation="rows", sort=[{"column": col("번호"), "direction": direction}])
        assert [row.row_index for row in page.rows] == expected  # 1 and 1.0 tie: row order
        assert page.warnings == ["unconfirmed_unit"]  # the rows return 코드·혼합 values (unit unconfirmed)


# --- R09 --------------------------------------------------------------------------------------------------------


def _cells(ranges):
    """(rows, columns) per range; a `row_range` (every column of the rows) has columns None."""
    found = []
    for item in ranges:
        if item.range.kind == "row_range":
            found.append(((item.range.row_range.start_row, item.range.row_range.end_row), None))
        else:
            cells = item.range.cell_range
            found.append(((cells.start_row, cells.end_row), (cells.start_col, cells.end_col)))
    return sorted(found, key=lambda pair: (pair[1] or (-1, -1), pair[0]))


def text(value):
    return {"raw": value, "value": value, "value_type": "text"}


def test_checked_ranges_name_the_cells_the_conditions_and_the_operation_read(loaded):
    # The table is A1:G6 with one header row: dataset row_index r is table row r + 1.
    none = run(loaded, operation="count", filters=where("부서", "eq", text("없음")))
    assert none.value.value == 0 and none.source_ranges == []
    assert _cells(none.checked_ranges) == [((1, 5), (0, 0))]  # the filter column over every row in range
    one = run(loaded, operation="sum", column=col("단가(원)"), filters=where("부서", "eq", text("개발")))
    assert one.value.value == 30
    assert _cells(one.source_ranges) == [((3, 3), (4, 4))]  # not 금액·코드·혼합·연도·번호
    assert _cells(one.checked_ranges) == [((1, 5), (0, 0)), ((3, 3), (4, 4))]
    split = run(loaded, operation="sum", column=col("단가(원)"), filters=where("부서", "ne", text("개발")))
    assert split.value.value == 120 and _cells(split.source_ranges) == [((1, 2), (4, 4)), ((4, 5), (4, 4))]
    grouped = run(loaded, operation="sum", column=col("단가(원)"), group_by=col("부서"))
    assert _cells(grouped.source_ranges) == _cells(grouped.checked_ranges) == [((1, 5), (0, 0)), ((1, 5), (4, 4))]
    everything = run(loaded, operation="count")  # no cell is read: the rows in range are the input
    assert _cells(everything.source_ranges) == _cells(everything.checked_ranges) == [((1, 5), None)]
    page = run(loaded, operation="rows", sort=[{"column": col("번호"), "direction": "desc"}],
               filters=where("부서", "eq", text("지원")), limit=1)
    assert [row.row_index for row in page.rows] == [4]
    assert _cells(page.source_ranges) == [((5, 5), None)]  # the returned row, every column projected
    assert _cells(page.checked_ranges) == [((1, 5), (0, 0)), ((5, 5), (1, 5)), ((4, 5), (6, 6))]  # cells read once


def offset_xlsx() -> bytes:
    """A table at C3:E9 (header row 3, data rows 4–8, a declared totals row 9) with sheet row 6 hidden."""
    book = Workbook()
    sheet = book.active
    sheet.title = "위치"
    for index, row in enumerate([["이름", "금액(원)", "번호"], ["가", 10, 1], ["나", 20, 2], ["다", 30, 3],
                                 ["라", 40, 4], ["마", 50, 5], ["합계", 150, None]]):
        for column, value in enumerate(row):
            sheet.cell(row=3 + index, column=3 + column, value=value)
    sheet.row_dimensions[6].hidden = True
    sheet.add_table(Table(displayName="Offset", ref="C3:E9", totalsRowCount=1))
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_ranges_are_table_coordinates_not_dataset_rows(world):
    document_id = world.upload(offset_xlsx(), name="offset.xlsx").document_id
    world.run()
    tables = world.stores.models.list_elements(document_id, 1, element_type="table").items
    [table] = [item for item in tables if item.extension and item.extension.data.get("representation") == "dataset"]
    assert table.source_locations[0].a1_range == "C3:E9"
    loaded = (world, element_ref(table), world.ingestion.search.capture_snapshot(context()))
    # data rows 4, 5, 7, 8 are table rows 1, 2, 4, 5 (row 6 hidden, row 9 a confirmed total); C–E are columns 0–2
    result = run(loaded, operation="sum", column=col("금액(원)"), include_hidden_rows=False,
                 filters=where("이름", "ne", text("나")))
    assert result.value.value == 100
    assert _cells(result.source_ranges) == [((1, 1), (1, 1)), ((4, 5), (1, 1))]
    assert _cells(result.checked_ranges) == [((1, 2), (0, 0)), ((4, 5), (0, 0)), ((1, 1), (1, 1)),
                                             ((4, 5), (1, 1))]
    page = run(loaded, operation="rows", sort=[{"column": col("번호"), "direction": "desc"}], limit=1)
    assert [row.source_row for row in page.rows] == [8] and _cells(page.source_ranges) == [((5, 5), None)]


# --- R22–R24 ----------------------------------------------------------------------------------------------------

# 이름: text needing one normalization rule (ß, dotted İ, a tab and a no-break space that are blank, hyphen order)
# and a blank cell. 수량: plain numbers (unit unconfirmed).
TEXTS = [["이름", "수량"], ["Straße", 1], ["\t", 2], [None, 3], [" ", 4], ["a-c", 5], ["ab", 6], ["İ", 7]]


@pytest.fixture
def texts(world):
    book = Workbook()
    sheet = book.active
    sheet.title = "텍스트"
    for row in TEXTS:
        sheet.append(row)
    sheet.add_table(Table(displayName="Texts", ref="A1:B8"))
    buffer = io.BytesIO()
    book.save(buffer)
    document_id = world.upload(buffer.getvalue(), name="texts.xlsx").document_id
    world.run()
    tables = world.stores.models.list_elements(document_id, 1, element_type="table").items
    [table] = [item for item in tables if item.extension and item.extension.data.get("representation") == "dataset"]
    rows = world.stores.datasets.list_rows(table.extension.data["dataset_id"])
    assert [row.values[0].value for row in rows] == ["Straße", "\t", None, " ", "a-c", "ab", "İ"]
    assert rows[0].values[1].unit_state == "unconfirmed"
    return world, element_ref(table), world.ingestion.search.capture_snapshot(context())


def test_both_stores_fold_text_and_test_blanks_by_one_rule(texts):
    def count(operator, value=None):
        rule = {"column": col("이름"), "operator": operator, "blanks": "exclude"}
        return run(texts, operation="count", filters=[rule | ({"value": text(value)} if value else {})]).value.value

    assert (count("eq", "STRASSE"), count("eq", "straße"), count("eq", "i"), count("eq", " AB ")) == (0, 1, 1, 1)
    assert (count("is_blank"), count("not_blank"), count("contains", "-")) == (3, 4, 1)
    page = run(texts, operation="rows", sort=[{"column": col("이름"), "direction": "asc"}],
               filters=[{"column": col("이름"), "operator": "not_blank", "blanks": "exclude"}])
    assert [row.values[0].value for row in page.rows] == ["a-c", "ab", "İ", "Straße"]  # code point order
    assert [row.row_index for row in run(texts, operation="rows", filters=where("이름", "lt", text("ab"))).rows] == [4]


def test_blank_values_form_one_group_on_both_stores(texts):
    groups = run(texts, operation="count", group_by=col("이름"))
    assert sorted((group.key.value_type, group.row_count) for group in groups.groups) == [
        ("empty", 3), ("text", 1), ("text", 1), ("text", 1), ("text", 1)]
    buckets = run(texts, operation="distribution", column=col("이름"), limit=1)
    assert [(bucket.value.value_type, bucket.count) for bucket in buckets.buckets] == [("empty", 3)]
    assert buckets.omitted_count == 4


def test_only_results_returning_numbers_without_a_unit_warn(texts):
    assert run(texts, operation="rows").warnings == ["unconfirmed_unit"]  # returned 수량 values
    assert run(texts, operation="rows", filters=where("이름", "eq", text("x"))).warnings == []  # nothing returned
    assert run(texts, operation="count").warnings == []  # no value read
    read = run(texts, operation="count", filters=[{"column": col("수량"), "operator": "not_blank",
                                                   "blanks": "exclude"}])
    assert read.value.value == 7 and read.warnings == []  # a filter compares them as written; no number returned
    assert run(texts, operation="count", filters=[{"column": col("이름"), "operator": "not_blank",
                                                   "blanks": "exclude"}]).warnings == []


# --- R23-1: blanks tie on every sort key and keep row order ----------------------------------------------------


def test_blank_values_keep_row_order_when_sorted(texts):
    page = run(texts, operation="rows", sort=[{"column": col("이름"), "direction": "asc"}])
    blanks = [row.row_index for row in page.rows if row.values[0].value is None or not str(row.values[0].value).strip()]
    assert blanks == [1, 2, 3]  # tab, empty cell, no-break space: row order, as in memory


# --- R21: a percent aggregate stays a percent ----------------------------------------------------------------------


def _percent_xlsx() -> bytes:
    """달성률: percent-formatted cells. 목표율(%): the unit only in the header (10 → 10 %), and one cell with its
    own percent format (0.2 → 20 %, never converted again)."""
    book = Workbook()
    sheet = book.active
    sheet.title = "비율"
    for row in [["부서", "달성률", "목표율(%)"], ["영업", 0.1, 10], ["영업", 0.2, 0.2], ["개발", 0.3, 30]]:
        sheet.append(row)
    for cell in ("B2", "B3", "B4", "C3"):
        sheet[cell].number_format = "0%"
    sheet.add_table(Table(displayName="Rates", ref="A1:C4"))
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_a_percent_aggregate_keeps_its_percent_type(world):
    from decimal import Decimal
    document_id = world.upload(_percent_xlsx(), name="rates.xlsx").document_id
    world.run()
    tables = world.stores.models.list_elements(document_id, 1, element_type="table").items
    [table] = [item for item in tables if item.extension and item.extension.data.get("representation") == "dataset"]
    loaded = (world, element_ref(table), world.ingestion.search.capture_snapshot(context()))
    average = run(loaded, operation="average", column=col("달성률"))
    assert average.value.value_type == "percent" and average.value.value == Decimal("0.2")
    assert average.value.amount_text() == "20 %"  # 10 %, 20 %, 30 % average to 20 %, never 0.2 %
    grouped = run(loaded, operation="average", column=col("달성률"), group_by=col("부서"))
    assert {group.key.value: group.value.amount_text() for group in grouped.groups} == {"영업": "15 %",
                                                                                         "개발": "30 %"}
    fails(loaded, "UNIT_MISMATCH", operation="sum", column=col("달성률"),
          target_unit={"unit": "%", "scale": "1000"})
    header = run(loaded, operation="average", column=col("목표율(%)"))  # R21-1: a % header gives ratios
    assert header.value.value_type == "percent" and header.value.amount_text() == "20 %"
    matched = run(loaded, operation="count", filters=where("목표율(%)", "eq", number(30, unit="%")))
    assert matched.value.value == 1  # a condition of 30 % compares with the ratio 0.3
