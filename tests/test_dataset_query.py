"""Design table-datasets §7–§9: views, typed results, lineage and warnings of model-written SQL."""
from types import SimpleNamespace

import pytest
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import ElementRef, QualityStatus, SourceLocation
from indexer.datasets.build import DatasetBuilder
from indexer.datasets.pool import QueryPool
from indexer.datasets.query import QueryService, QueryTarget
from indexer.store.base import MemoryDatabase
from indexer.store.datasets.memory import MemoryTableDatasetStore
from indexer.store.objects.filesystem import FileSystemObjectStore
from indexer.tables.grid import grid_from_html

HTML = ('<table><tr><th>학과</th><th>입학년도</th><th>입학생(명)</th><th>장학금(천원)</th></tr>'
        '<tr><td>토목공학과(3)</td><td>2019</td><td>23</td><td>1,200</td></tr>'
        '<tr><td>건축공학과</td><td>2019</td><td>17</td><td>800</td></tr>'
        '<tr><td>Seoul</td><td>2020</td><td>30</td><td>1,500</td></tr></table>')
LOCATION = SourceLocation(document_id="d", source_unit_id="u", unit_kind=SourceUnitKind.PAGE, page_number=1)


class Models:
    def _preparing(self, *args):
        pass


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    objects = FileSystemObjectStore(tmp_path_factory.mktemp("objects"))
    builder = DatasetBuilder(objects, MemoryTableDatasetStore(MemoryDatabase(), Models()))
    targets = []
    for alias, element_id in (("t1", "e1"), ("t2", "e2")):
        built = builder.build("d", 1, element_id, LOCATION, grid_from_html(HTML, origin="source"), 1)
        ref = ElementRef.model_validate({"document_id": "d", "generation": 1, "element_id": element_id,
                                         "element_type": "table"})
        targets.append(QueryTarget(alias, ref, SimpleNamespace(quality_status=QualityStatus.ACCEPTED),
                                   built.dataset))
    pool = QueryPool(1)
    service = QueryService(objects, pool)
    yield lambda sql, count=1: service.run(targets[:count], sql, "test")
    pool.close()


def raw(result):
    return [[value.raw for value in row] for row in result.rows]


def test_sums_are_in_base_units_with_group_lineage(run):
    result = run('select "학과", sum("장학금(천원)") as m from t1 group by 1 order by 1')
    assert raw(result) == [["Seoul", "1500000"], ["건축공학과", "800000"], ["토목공학과(3)", "1200000"]]
    assert result.columns[1].unit == "원" and result.lineage.level == "group"
    assert [[(item.ranges[0].start_row, item.row_count) for item in row] for row in result.lineage.rows] == [
        [(3, 1)], [(2, 1)], [(1, 1)]]


@pytest.mark.parametrize("quality", list(QualityStatus))
def test_only_unprocessed_cells_keep_a_result_from_being_confirmed(tmp_path, quality):
    """1.5 (#77): a parser's table is read as it was extracted; an unprocessed one was never settled."""
    objects, target = _cross_tab(tmp_path, HTML)
    target = QueryTarget("t", target.ref, SimpleNamespace(quality_status=quality), target.dataset)
    pool = QueryPool(1)
    try:
        result = QueryService(objects, pool).run([target], 'select count(*) as n from t', "test")
    finally:
        pool.close()
    assert ("unprocessed_cells_used" in result.warnings) == (quality == QualityStatus.UNPROCESSED)


def test_duplicate_result_names_keep_their_own_values(run):
    result = run('select "학과", "학과" from t1 order by _row')
    assert raw(result)[0] == ["토목공학과(3)", "토목공학과(3)"]
    result = run('select "학과" as x, "입학생(명)" as x from t1 order by _row')
    assert raw(result)[0] == ["토목공학과(3)", "23"]


def test_a_count_over_a_value_no_row_holds_names_similar_values(run):
    result = run('select count(*) as n from t1 where "학과" = \'토목공학과\'')
    assert raw(result) == [["0"]] and "filter_value_not_found" in result.warnings
    assert result.unmatched_values == [{"column": "학과", "value": "토목공학과", "similar_values": ["토목공학과(3)"]}]


def test_case_folded_conditions_are_probed_as_written(run):
    result = run('select count(*) from t1 where lower("학과") = \'seoul\' and "입학년도" = 2019')
    assert raw(result) == [["0"]] and "filter_value_not_found" not in result.warnings


def test_empty_results_of_having_are_unverified(run):
    result = run('select "학과", count(*) from t1 group by 1 having "학과" = \'없는값\' order by 1')
    assert result.row_count == 0 and "empty_result_unverified" in result.warnings


def test_cells_view_numbers_are_in_the_base_unit(run):
    result = run("select sum(num) from t1__cells where unit = '원'")
    assert raw(result) == [["3500000"]]


def test_tables_read_in_a_subquery_are_evidence_as_whole_tables(run):
    result = run('select "학과" from t1 where "학과" in (select "학과" from t2) order by _row', count=2)
    assert result.lineage.level == "row"
    whole = [ref for ref in result.source_ranges if ref.range is None]
    assert [ref.element_id for ref in whole] == ["e2"]


def test_unaliased_result_columns_get_readable_names(run):
    result = run('select sum("입학생(명)"), count(*), count(distinct "학과"), "입학년도" + 1 from t1 '
                 'group by "입학년도" order by 1')
    assert [column.name for column in result.columns] == ["입학생(명) 합계", "건수", "학과 고유 건수", "입학년도 + 1"]
    assert not any('"' in column.name or "count_star" in column.name for column in result.columns)
    result = run('select "학과", "입학년도" from t1 order by _row')
    assert [column.name for column in result.columns] == ["학과", "입학년도"]


def test_decimal_results_drop_the_zeros_of_their_sql_scale(run):
    result = run("select sum(num) from t1__cells where unit = '원'")
    assert raw(result) == [["3500000"]] and result.rows[0][0].value_type == "integer"


def test_like_conditions_are_rechecked_with_their_own_case_rule(run):
    result = run("select count(*) from t1 where \"학과\" like '%seoul%'")
    assert raw(result) == [["0"]] and "filter_value_not_found" in result.warnings
    assert result.unmatched_values == [{"column": "학과", "value": "%seoul%", "similar_values": ["Seoul"]}]
    result = run("select count(*) from t1 where contains(\"학과\", 'seoul')")
    assert result.unmatched_values[0]["value"] == "seoul" and "filter_value_not_found" in result.warnings
    result = run("select count(*) from t1 where \"학과\" ilike '%seoul%' and \"입학년도\" = 2019")
    assert raw(result) == [["0"]] and "filter_value_not_found" not in result.warnings


def test_a_cross_tab_row_header_named_unit_keeps_the_unit_column(tmp_path):
    objects = FileSystemObjectStore(tmp_path)
    builder = DatasetBuilder(objects, MemoryTableDatasetStore(MemoryDatabase(), Models()))
    html = ('<table><tr><th>구분</th><th>단위</th><th>2022</th><th>2023</th></tr>'
            '<tr><td>매출</td><td>억원</td><td>10</td><td>20</td></tr></table>')
    built = builder.build("d", 1, "e9", LOCATION, grid_from_html(html, origin="source"), 1)
    ref = ElementRef.model_validate({"document_id": "d", "generation": 1, "element_id": "e9", "element_type": "table"})
    target = QueryTarget("t", ref, SimpleNamespace(quality_status=QualityStatus.ACCEPTED), built.dataset)
    pool = QueryPool(1)
    try:
        result = QueryService(objects, pool).run([target], 'select "단위 #2", "단위", "값" from t order by _row, 3',
                                                 "test")
    finally:
        pool.close()
    assert [column.name for column in result.columns] == ["단위 #2", "단위", "값"]
    assert raw(result)[0][0] == "억원" and raw(result)[0][1] != "억원"


def _cross_tab(tmp_path, html):
    objects = FileSystemObjectStore(tmp_path)
    builder = DatasetBuilder(objects, MemoryTableDatasetStore(MemoryDatabase(), Models()))
    built = builder.build("d", 1, "e8", LOCATION, grid_from_html(html, origin="source"), 1)
    ref = ElementRef.model_validate({"document_id": "d", "generation": 1, "element_id": "e8", "element_type": "table"})
    return objects, QueryTarget("t", ref, SimpleNamespace(quality_status=QualityStatus.ACCEPTED), built.dataset)


def test_numbers_of_no_unit_carry_the_row_headers_of_the_rows_read(tmp_path):
    """The parser applies no unit from a unit column; a result whose numbers have none lists the row headers of the
    rows it read (the unit column's value among them) for the model to judge."""
    objects, target = _cross_tab(tmp_path / "a", '<table><tr><th>구분</th><th>단위</th><th>2022</th><th>2023</th>'
                                                 '</tr><tr><td>매출</td><td>억원</td><td>10</td><td>20</td></tr>'
                                                 '<tr><td>인원</td><td>명</td><td>5</td><td>6</td></tr></table>')
    _, records = _cross_tab(tmp_path / "b", '<table><tr><th>구분</th><th>단위</th><th>2022</th><th>2023</th>'
                                            '<th>증감률</th></tr><tr><td>매출</td><td>억원</td><td>10</td><td>20</td>'
                                            '<td>100</td></tr><tr><td>인원</td><td>명</td><td>5</td><td>6</td>'
                                            '<td>20</td></tr></table>')
    pool = QueryPool(1)
    try:
        result = QueryService(objects, pool).run([target], 'select sum("값") as s from t where "구분" = \'매출\'',
                                                 "test")
        rows = QueryService(objects, pool).run([target], 'select "구분", "값" from t order by _row, "열 머리"', "test")
        ratio = QueryService(FileSystemObjectStore(tmp_path / "b"), pool).run(
            [records], 'select "증감률" from t where "구분" = \'매출\' order by _row', "test")
    finally:
        pool.close()
    assert raw(result) == [["30"]] and result.columns[0].unit_state == "unconfirmed"
    assert [(item.column, item.values, item.complete) for item in result.row_headers] == [
        ("구분", ["매출"], True), ("단위 #2", ["억원"], True), ("열 머리", ["2022", "2023"], True)]
    assert {item.column: item.values for item in rows.row_headers}["단위 #2"] == ["억원", "명"]
    assert raw(ratio) == [["100"]]  # as written: whether 억원 applies to a ratio is the model's judgment
    assert [(item.column, item.values) for item in ratio.row_headers] == [("구분", ["매출"]), ("단위", ["억원"])]


def test_numbers_of_a_confirmed_unit_carry_no_row_headers(run):
    result = run('select "학과", sum("장학금(천원)") as m from t1 group by 1 order by 1')
    assert result.columns[1].unit_state == "confirmed" and result.row_headers is None


def test_footnote_marks_are_read_from_the_cells_layer_of_a_large_table(tmp_path, monkeypatch):
    from indexer.datasets import access as access_module
    from indexer.datasets.access import DatasetAccess
    objects = FileSystemObjectStore(tmp_path)
    catalog = MemoryTableDatasetStore(MemoryDatabase(), Models())
    marked = HTML.replace("<td>23</td>", "<td>23*</td>").replace("<td>1,500</td>", "<td>1,500주1)</td>")
    built = DatasetBuilder(objects, catalog).build("d", 1, "e1", LOCATION, grid_from_html(marked, origin="source"), 1)
    ref = ElementRef.model_validate({"document_id": "d", "generation": 1, "element_id": "e1",
                                     "element_type": "table"})
    element = SimpleNamespace(quality_status=QualityStatus.ACCEPTED)
    monkeypatch.setattr(access_module, "keeps_all_cells", lambda element: False)  # read the cells layer
    access = DatasetAccess(catalog, objects, QueryPool(1))
    try:
        assert access.notes(ref, element, built.dataset) == (["*", "주1)"], True)
        assert access.notes(ref, element, built.dataset, {1}) == (["*"], True)   # source row 1: 토목공학과
        assert access.notes(ref, element, built.dataset, {2}) == ([], True)
    finally:
        access.close()
