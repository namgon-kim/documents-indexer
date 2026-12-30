"""Design table-datasets §3–§6: the common grid, value grammar, structure analysis and dataset layers."""
from datetime import date
from decimal import Decimal

import pytest
from indexer.tables.layers import CELL_COLUMNS, build_layers
from indexer.tables.structure import analyze, is_total_label
from indexer.tables.values import excel_decimal, from_source, parse_text

from tests.support.grid import grid_from_html, grid_from_rows


@pytest.mark.parametrize(("text", "kind", "value"), [
    ("1,234", "number", Decimal(1234)),
    ("(1,234)", "number", Decimal(-1234)),
    ("△12", "number", Decimal(-12)),
    ("▲3", "number", Decimal(3)),
    ("−7", "number", Decimal(-7)),
    ("１２３", "number", Decimal(123)),
    ("12.5%", "percent", Decimal("0.125")),
    ("1,200원", "number", Decimal(1200)),
    ("₩1,000", "number", Decimal(1000)),
    ("12*", "number", Decimal(12)),
    ("45 주1)", "number", Decimal(45)),
    ("-", "empty", None),
    ("해당 없음", "empty", None),
    ("N/A", "empty", None),
    ("2019-03-01", "date", date(2019, 3, 1)),
    ("2019년 3월 1일", "date", date(2019, 3, 1)),
    ("1,23", "text", "1,23"),
    ("학과(3)", "text", "학과(3)"),
])
def test_value_grammar(text, kind, value):
    parsed = parse_text(text)
    assert (parsed.kind, parsed.value) == (kind, value)


def test_cell_units_are_kept_and_not_applied():
    parsed = parse_text("3천원")
    assert (parsed.value, parsed.unit, parsed.scale) == (Decimal(3), "원", Decimal(1000))
    assert parse_text("12*").note == "*"


def test_excel_numbers_keep_fifteen_significant_digits():
    assert excel_decimal(0.1 + 0.2) == (Decimal("0.3"), 1)
    assert excel_decimal(1234.0) == (Decimal(1234), 0)
    assert from_source("number", 0.125, percent=True).kind == "percent"


def test_html_merges_and_parser_quality():
    grid = grid_from_html('<table><tr><th rowspan="2">구분</th><th colspan="2">2019</th></tr>'
                          '<tr><th>남</th><th>여</th></tr><tr><td>토목</td><td>1</td><td>2</td></tr></table>',
                          origin="parser", page=3)
    assert (grid.rows, grid.cols) == (3, 3)
    assert all(cell.quality == "degraded" for cell in grid.cells)
    assert [[cell.text for cell in row] for row in grid.anchors()][1] == ["구분", "남", "여"]
    structure = analyze(grid)
    assert structure.header_source == "source" and structure.header_rows == (0, 1)
    assert [column.name for column in structure.columns] == ["구분", "2019 > 남", "2019 > 여"]


def test_header_inferred_from_type_change_and_title_row():
    structure = analyze(grid_from_rows([["학생 현황 (단위: 천명)", "", ""], ["학과", "남", "여"],
                                        ["토목", "10", "13"], ["건축", "5", "-"], ["합계", "15", "13"]]))
    assert structure.row_kinds == ("title", "header", "data", "data", "total")
    assert structure.caption == "학생 현황 (단위: 천명)"
    assert structure.state == "inferred" and [column.col for column in structure.columns if column.row_header] == [0]


def test_first_data_row_with_a_missing_number_is_not_a_header():
    structure = analyze(grid_from_rows([["이름", "학과", "인원"], ["홍", "토목", "-"], ["김", "건축", "4"]]))
    assert structure.header_rows == (0,)


def test_text_only_table_header_rule():
    assert analyze(grid_from_rows([["이름", "학과"], ["홍길동", "토목"], ["김철수", "건축"]])).header_rows == (0,)
    assert analyze(grid_from_rows([["홍길동", "토목"], ["홍길동", "건축"]])).header_rows == ()


def test_period_header():
    structure = analyze(grid_from_rows([["지역", "2019", "2020", "2021"], ["서울", "1", "2", "3"],
                                        ["부산", "4", "5", "6"]]))
    assert structure.header_rows == (0,) and structure.shape == "cross_tab"


def test_subtotals_and_totals_are_verified():
    structure = analyze(grid_from_rows([["구분", "인원"], ["가", "1"], ["나", "2"], ["소계", "3"], ["다", "4"],
                                        ["소계", "4"], ["합계", "7"], ["총계", "9"]]))
    assert structure.row_kinds[1:] == ("data", "data", "total", "data", "total", "total", "uncertain_total")
    assert is_total_label("합 계") and is_total_label("Total") and not is_total_label("합계액")


def test_total_columns():
    grid = grid_from_html('<table><tr><th rowspan="2">구분</th><th colspan="3">2019</th></tr>'
                          '<tr><th>남</th><th>여</th><th>계</th></tr>'
                          '<tr><td>토목</td><td>1</td><td>2</td><td>3</td></tr>'
                          '<tr><td>건축</td><td>4</td><td>5</td><td>8</td></tr></table>', origin="source")
    assert analyze(grid).columns[3].kind == "uncertain_total"


def test_records_layer_types_units_and_merges():
    grid = grid_from_html('<table><tr><th>구분</th><th>금액(천원)</th><th>비율(%)</th></tr>'
                          '<tr><td rowspan="2">가</td><td>1,200</td><td>12.5</td></tr>'
                          '<tr><td>3,000</td><td>7</td></tr><tr><td>나</td><td>-</td><td>1</td></tr></table>',
                          origin="source")
    layers = build_layers(grid, analyze(grid))
    assert layers.layout == "records"
    _, amount, ratio = layers.content_columns
    assert (amount.sql_type, amount.unit, amount.unit_scale, amount.unit_state) == \
        ("DECIMAL(38,0)", "원", Decimal(1000), "confirmed")
    assert (amount.unparsed_count, amount.null_count) == (0, 1)
    assert (ratio.value_type, ratio.sql_type) == ("percent", "DECIMAL(38,3)")
    assert [record[5:] for record in layers.records] == [
        ("가", Decimal(1200), Decimal("0.125")), ("가", Decimal(3000), Decimal("0.070")), ("나", None, Decimal("0.010"))]
    assert [record[1] for record in layers.records] == [[1], [2], [3]]
    assert len(layers.cells) == len(grid.cells) and len(layers.cells[0]) == len(CELL_COLUMNS)


def test_mostly_numeric_columns_hold_numbers_and_count_the_rest():
    rows = [["구분", "인원"]] + [[f"항목{i}", str(i)] for i in range(20)] + [["기타", "확인 중"]]
    grid = grid_from_rows(rows)
    layers = build_layers(grid, analyze(grid))
    count = layers.content_columns[1]
    assert (count.sql_type, count.unparsed_count) == ("DECIMAL(38,0)", 1)
    assert layers.records[-1][-1] is None
    fewer = grid_from_rows(rows[:5] + [["기타", "확인 중"]])
    assert build_layers(fewer, analyze(fewer)).content_columns[1].sql_type == "VARCHAR"


def test_long_layer_keeps_row_label_units_as_written():
    """Row labels of several units make a cross table, but a label's unit is evidence, not the unit of its
    numbers: only a unit the cell itself states is confirmed."""
    grid = grid_from_rows([["항목", "2019", "2020"], ["매출액(억원)", "10", "12.5"], ["비율(%)", "10", "12"],
                           ["직원수", "100명", "120명"]])
    layers = build_layers(grid, analyze(grid))
    assert layers.layout == "long"
    values = [(record[7], record[8], record[9], record[10], record[11], record[12]) for record in layers.records]
    assert values[0] == ("매출액(억원)", "2019", Decimal("10.00"), None, None, "unconfirmed")
    assert values[2] == ("비율(%)", "2019", Decimal("10.00"), None, None, "unconfirmed")
    assert values[5] == ("직원수", "2020", Decimal("120.00"), "명", None, "confirmed")


def test_only_the_lowest_header_and_the_cell_confirm_a_unit():
    """An upper header and the caption may not apply to every number under them (비중 under 매출액(억원))."""
    grid = grid_from_rows([["구분", "매출액(억원)", "매출액(억원)", "인원(명)"], ["구분", "금액", "비중", "인원(명)"],
                           ["A", "10", "40", "3"], ["B", "15", "60", "4"]], header_rows=2,
                          caption="매출 현황 (단위: 억원)")
    structure = analyze(grid)
    units = {column.name: column.unit.unit if column.unit else None for column in structure.columns}
    assert units == {"구분": None, "매출액(억원) > 금액": None, "매출액(억원) > 비중": None, "인원(명)": "명"}
    empty = analyze(grid_from_rows([["구분", "매출액(억원)", "매출액(억원)"], ["구분", "2022", ""],
                                    ["A", "10", "11"], ["B", "15", "16"]], header_rows=2))
    assert [column.unit for column in empty.columns] == [None, None, None]   # an empty lowest cell takes nothing


def test_key_value_layer():
    grid = grid_from_rows([["대표자", "홍길동"], ["주소", "서울"], ["설립일", "2020-01-01"]])
    layers = build_layers(grid, analyze(grid))
    assert layers.layout == "key_value"
    assert [record[5:] for record in layers.records][2] == ("설립일", "2020-01-01")


def test_irregular_tables_keep_only_cells():
    grid = grid_from_rows([["", ""], ["", ""]])
    layers = build_layers(grid, analyze(grid))
    assert layers.layout == "none" and layers.records == () and layers.cells


def test_tables_split_across_pages_merge_without_repeated_headers():
    from indexer.tables.grid import merge_grids

    first = grid_from_html("<table><tr><th>학과</th><th>인원</th></tr><tr><td>토목</td><td>1</td></tr></table>",
                           origin="parser", page=3)
    second = grid_from_html("<table><tr><th>학과</th><th>인원</th></tr><tr><td>건축</td><td>2</td></tr></table>",
                            origin="parser", page=4)
    merged = merge_grids([(first, 3), (second, 4)])
    assert merged.rows == 3 and [(part.page, part.first_row, part.last_row) for part in merged.fragments] == [
        (3, 0, 1), (4, 2, 2)]
    layers = build_layers(merged, analyze(merged))
    assert [record[5:] for record in layers.records] == [("토목", Decimal(1)), ("건축", Decimal(2))]


def test_docx_merges_become_spans_written_once():
    import docx
    from docx.oxml import OxmlElement
    from indexer.parsing.native_documents import docx_table_html

    document = docx.Document()
    table = document.add_table(rows=3, cols=2)
    for row in range(3):
        for col in range(2):
            table.cell(row, col).text = "구분" if (row, col) == (0, 0) else f"v{row}{col}"
    table.cell(1, 0).merge(table.cell(2, 0))
    table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    grid = grid_from_html(docx_table_html(table), origin="source")
    assert [(cell.row, cell.col, cell.row_span, cell.header) for cell in grid.cells][:3] == [
        (0, 0, 1, True), (0, 1, 1, True), (1, 0, 2, None)]


def test_markdown_pipe_tables():
    from indexer.ingestion.routes.local import markdown_table

    html = markdown_table("| 학과 | 인원(명) |\n|---|---:|\n| 토목 | 23 |\n| 건축 |")
    grid = grid_from_html(html, origin="source")
    structure = analyze(grid)
    assert structure.header_source == "source" and structure.columns[1].unit.unit == "명"
    assert markdown_table("값 | 설명\n그냥 문장") is None



def test_pieces_of_a_long_row_repeat_its_leading_cells():
    from indexer.element_types.represent import ROW_GROUP_CHARS, _grouped

    line = "No.: 35 | Feature: Health-aware Routing | " + " | ".join(f"설명{i}: " + "값 " * 120 for i in range(4))
    pieces = _grouped([line])
    assert len(pieces) > 1 and all(piece.startswith("No.: 35 | Feature: Health-aware Routing") for piece in pieces)
    assert all(len(piece) <= ROW_GROUP_CHARS for piece in pieces)



def test_totals_above_their_rows_are_verified():
    top = analyze(grid_from_rows([["구분", "인원"], ["합계", "6"], ["가", "1"], ["나", "2"], ["다", "3"]]))
    assert top.row_kinds[1:] == ("total", "data", "data", "data")
    groups = analyze(grid_from_rows([["구분", "인원"], ["총계", "10"], ["소계", "3"], ["가", "1"], ["나", "2"],
                                     ["소계", "7"], ["다", "7"]]))
    assert groups.row_kinds[1:] == ("total", "total", "data", "data", "total", "data")
    wrong = analyze(grid_from_rows([["구분", "인원"], ["합계", "9"], ["가", "1"], ["나", "2"]]))
    assert wrong.row_kinds[1] == "uncertain_total"


def test_a_row_header_named_like_a_long_layout_column_gives_way():
    grid = grid_from_html('<table><tr><th>구분</th><th>단위</th><th>2022</th><th>2023</th></tr>'
                          '<tr><td>매출</td><td>억원</td><td>10</td><td>20</td></tr>'
                          '<tr><td>인원</td><td>명</td><td>5</td><td>6</td></tr></table>', origin="source")
    layers = build_layers(grid, analyze(grid))
    names = [column.name for column in layers.content_columns]
    assert layers.layout == "long" and names[:2] == ["구분", "단위 #2"]
    assert len({name.casefold() for name in names}) == len(names)
