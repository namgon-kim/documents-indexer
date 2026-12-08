"""Design §7.1, §8.1: the query process loads only the requested tables, locks the session, bounds time, memory
and results, and never puts cell values into error messages."""
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from indexer.datasets import pool as pool_module
from indexer.datasets.errors import (
    QUERY_LIMIT,
    QUERY_TIMEOUT,
    SQL_INVALID,
    SQL_NOT_ALLOWED,
    DatasetQueryError,
)
from indexer.datasets.masking import MASK, mask_message
from indexer.datasets.pool import QueryPool
from indexer.datasets.sandbox import QueryJob, QueryLimits, SourceFile, _connect, run_job
from pyarrow import ipc

SECRET = "비밀값-7731"


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "records.parquet"
    table = pa.table({
        "c0": pa.array([f"학과{i % 3}" for i in range(150)]),
        "c1": pa.array(list(range(150)), pa.int64()),
        "c2": pa.array([SECRET if i == 7 else str(i) for i in range(150)]),
    })
    pq.write_table(table, path)
    return path


def job(source, sql, **limits):
    return QueryJob(
        sources=(SourceFile("_s0", str(source)),),
        views=(("t1", 'SELECT c0 AS "학과", c1 AS "인원", c2 AS "비고" FROM _s0'),),
        sql=sql, limits=QueryLimits(**limits), names=("학과", "인원", "비고"))


def rows(output):
    return ipc.open_stream(output.arrow_ipc).read_all().to_pylist()


def test_runs_a_query_over_the_view(source):
    output = run_job(job(source, 'select "학과", sum("인원") as n from t1 group by 1 order by 1'))
    assert rows(output) == [{"학과": "학과0", "n": sum(range(0, 150, 3))},
                            {"학과": "학과1", "n": sum(range(1, 150, 3))},
                            {"학과": "학과2", "n": sum(range(2, 150, 3))}]
    assert output.row_count == 3 and not output.truncated


def test_keeps_the_first_rows_and_counts_all(source):
    output = run_job(job(source, 'select "인원" from t1 order by "인원"'))
    assert len(rows(output)) == 100 and output.row_count == 150 and output.truncated


def test_validates_again_and_hides_internal_tables(source):
    for sql in ("select * from _s0 order by 1", "select * from query('select 1')", "copy t1 to 'x.csv'"):
        with pytest.raises(DatasetQueryError) as caught:
            run_job(job(source, sql))
        assert caught.value.code == SQL_NOT_ALLOWED


def test_locked_session_refuses_files_extensions_and_settings(source, tmp_path):
    """The second line: even SQL that skipped validation cannot write files, attach or change settings."""
    con = _connect(job(source, "select 1"))
    target = tmp_path / "out.csv"
    for statement in (f"COPY t1 TO '{target}'", f"COPY t1 TO '{source}' (FORMAT parquet)",
                      f"ATTACH '{tmp_path / 'x.db'}' AS x", f"SELECT * FROM read_parquet('{source}')",
                      "LOAD httpfs", "SET enable_external_access = true", "SET threads = 4"):
        with pytest.raises(Exception):  # noqa: B017 - PermissionException or InvalidInputException
            con.execute(statement)
    assert not target.exists()
    assert pq.read_table(source).num_rows == 150


def test_cast_errors_do_not_carry_cell_values(source):
    with pytest.raises(DatasetQueryError) as caught:
        run_job(job(source, 'select cast("비고" as integer) as v from t1 order by 1'))
    assert caught.value.code == SQL_INVALID
    assert SECRET not in caught.value.message and "7731" not in caught.value.message


def test_bind_errors_keep_known_names():
    message = mask_message('Binder Error: Referenced column "학번" not found in FROM clause! Candidate bindings: '
                           '"학과"\nLINE 1: ...', names=("학과",), runtime=False)
    assert '"학과"' in message and "LINE" not in message
    runtime = mask_message("Conversion Error: Could not convert string '홍길동' to INT32 when casting from "
                           "source column 비고 (value 12,345)", runtime=True)
    assert "홍길동" not in runtime and "12,345" not in runtime and MASK in runtime and "INT32" in runtime


def test_long_result_cells_are_refused(source):
    with pytest.raises(DatasetQueryError) as caught:
        run_job(job(source, 'select string_agg("비고", \',\') as s from t1', max_cell_chars=50))
    assert caught.value.code == QUERY_LIMIT


def test_large_results_are_refused(source):
    with pytest.raises(DatasetQueryError) as caught:
        run_job(job(source, 'select * from t1 order by "인원"', max_bytes=100))
    assert caught.value.code == QUERY_LIMIT


def test_interrupts_at_the_deadline(source):
    sql = 'select count(*) from t1 a, t1 b, t1 c, t1 d, t1 e where a."인원" + b."인원" + c."인원" > e."인원"'
    with pytest.raises(DatasetQueryError) as caught:
        run_job(job(source, sql, timeout_s=0.5))
    assert caught.value.code == QUERY_TIMEOUT


def test_pool_runs_jobs_and_recovers_after_a_timeout(source):
    pool = QueryPool(size=1)
    try:
        assert rows(pool.run(job(source, "select count(*) as n from t1"))) == [{"n": 150}]
        slow = 'select count(*) from t1 a, t1 b, t1 c, t1 d, t1 e where a."인원" + b."인원" > e."인원"'
        with pytest.raises(DatasetQueryError) as caught:
            pool.run(job(source, slow, timeout_s=0.5))
        assert caught.value.code == QUERY_TIMEOUT
        assert rows(pool.run(job(source, "select max(\"인원\") as m from t1"))) == [{"m": 149}]
    finally:
        pool.close()


def test_pool_kills_a_process_that_misses_its_deadline(source, monkeypatch):
    monkeypatch.setattr(pool_module, "_GRACE_S", -0.49)  # the parent gives up before the child interrupts
    pool = QueryPool(size=1)
    try:
        slow = 'select count(*) from t1 a, t1 b, t1 c, t1 d, t1 e where a."인원" + b."인원" > e."인원"'
        with pytest.raises(DatasetQueryError) as caught:
            pool.run(job(source, slow, timeout_s=0.5))
        assert caught.value.code == QUERY_TIMEOUT
        monkeypatch.setattr(pool_module, "_GRACE_S", 3.0)
        assert rows(pool.run(job(source, "select count(*) as n from t1"))) == [{"n": 150}]
    finally:
        pool.close()


def test_pool_reports_a_memory_budget_overrun(source):
    pool = QueryPool(size=1)
    try:
        with pytest.raises(DatasetQueryError) as caught:
            slow = 'select count(*) from t1 a, t1 b, t1 c, t1 d, t1 e where a."인원" + b."인원" > e."인원"'
            pool.run(job(source, slow, rss_limit_bytes=1, timeout_s=10))
        assert caught.value.code == QUERY_LIMIT
        assert rows(pool.run(job(source, "select count(*) as n from t1"))) == [{"n": 150}]
    finally:
        pool.close()



def test_errors_raised_while_running_never_carry_cell_text(source):
    with pytest.raises(DatasetQueryError) as caught:
        run_job(job(source, 'select regexp_matches(\'x\', "비고" || \'(\') as v from t1 order by 1'))
    assert caught.value.code == SQL_INVALID and SECRET not in caught.value.message
    assert "비밀값" not in caught.value.message


def test_cte_names_are_scoped_and_cannot_name_internal_tables(source):
    for sql in ["select * from (with _s0 as (select 1 as x) select x from _s0) q, _s0 order by 1",
                "with x as (select * from x) select * from x order by 1",
                "select * from (with x as (select 1 as a) select * from x) q, x order by 1"]:
        with pytest.raises(DatasetQueryError) as caught:
            run_job(job(source, sql))
        assert caught.value.code == SQL_NOT_ALLOWED


def test_the_parent_kills_a_process_past_its_memory_budget(source, monkeypatch):
    killed = []
    stop = pool_module._Worker.stop

    def record_stop(worker, *, kill=False):
        if kill:
            killed.append(worker.process.pid)
        return stop(worker, kill=kill)

    monkeypatch.setattr(pool_module, '_WATCH_S', 0.001)
    # Drive the parent's RSS branch independently of platform sampling and the child's watchdog.
    monkeypatch.setattr(pool_module, 'resident_bytes', lambda _pid: 2)
    monkeypatch.setattr(pool_module._Worker, 'stop', record_stop)
    pool = QueryPool(size=1)
    try:
        big = 'select length(string_agg(a."비고", \',\')) from t1 a, t1 b, t1 c order by 1'
        with pytest.raises(DatasetQueryError) as caught:
            pool.run(job(source, big, rss_limit_bytes=1, timeout_s=20))
        assert caught.value.code == QUERY_LIMIT
        assert len(killed) == 1
    finally:
        pool.close()
