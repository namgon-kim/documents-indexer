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
    assert raw(result) == [["3500000.000000000000"]]


def test_tables_read_in_a_subquery_are_evidence_as_whole_tables(run):
    result = run('select "학과" from t1 where "학과" in (select "학과" from t2) order by _row', count=2)
    assert result.lineage.level == "row"
    whole = [ref for ref in result.source_ranges if ref.range is None]
    assert [ref.element_id for ref in whole] == ["e2"]
