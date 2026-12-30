"""Design §7.3: model-written SQL is validated against allowlists of the pinned DuckDB AST."""
import time

import duckdb
import pytest
from indexer.datasets.errors import SQL_INVALID, SQL_NOT_ALLOWED, DatasetQueryError
from indexer.datasets.masking import mask_message
from indexer.datasets.sql_check import check_sql, require_order
from indexer.datasets.sql_functions import ALLOWED_FUNCTIONS, ALLOWED_WINDOW_FUNCTIONS, TABLE_FUNCTIONS

RELATIONS = {"t1", "t1__all", "t1__cells", "t2"}

ACCEPTED = [
    "select a, count(*) from t1 where b in ('x','y') group by a order by a",
    "with x as (select * from t1) select * from x join t2 using(a) order by 1",
    "select cast(b as decimal(38,2)), b::int, try_cast(a as varchar), a::date from t1 order by 1",
    "select * from (pivot t1 on a in ('x','y') using sum(b)) order by 1",
    "select * from (unpivot t1 on a, b into name k value v) order by 1",
    "select * from (values (1,'a'),(2,'b')) v(x,y) order by x",
    "select a, row_number() over (partition by a order by b) r from t1 qualify r = 1 order by a",
    "select sum(b) over w from t1 window w as (partition by a) order by 1",
    "select list_transform([1], x -> x + 1)",
    "select a collate nocase from t1 order by 1",
    "select interval 1 day, date '2020-01-01', 1.5::double",
    "select count(distinct a), sum(b) filter (where b is not null) from t1",
    "select * from t1 where exists (select 1 from t2 where t2.a = t1.a) order by all",
    "select coalesce(a, 1), ifnull(a, 2), nullif(a, 3), if(a, 1, 2) from t1 order by 1",
    "select * from unnest([1, 2]) as u(x) order by x",
    'select "학과명", sum("입학생 수") from t1 group by 1 order by 2 desc limit 5',
    "select * from t1 union all select * from t2 order by 1",
    "select a from t1 where a ilike '%x%' or jaro_winkler_similarity(a, 'x') > 0.9 order by a",
    "select r, c, text from t1__cells where contains(text, 'x') order by r, c",
]

REJECTED = [
    ("select 1; select 2", SQL_NOT_ALLOWED),
    ("copy t1 to 'x.csv'", SQL_NOT_ALLOWED),
    ("copy (select * from t1) to 'data.parquet'", SQL_NOT_ALLOWED),
    ("attach 'x.db' as x", SQL_NOT_ALLOWED),
    ("select * from query('select 1')", SQL_NOT_ALLOWED),
    ("select * from query_table('t1')", SQL_NOT_ALLOWED),
    ("select * from read_csv('/etc/hosts')", SQL_NOT_ALLOWED),
    ("select * from read_parquet('a.parquet')", SQL_NOT_ALLOWED),
    ("select * from read_text('a')", SQL_NOT_ALLOWED),
    ("select * from glob('*')", SQL_NOT_ALLOWED),
    ("pragma version", SQL_NOT_ALLOWED),
    ("call pragma_version()", SQL_NOT_ALLOWED),
    ("select * from information_schema.tables", SQL_NOT_ALLOWED),
    ("select * from duckdb_tables()", SQL_NOT_ALLOWED),
    ("select * from duckdb_settings()", SQL_NOT_ALLOWED),
    ("select getenv('HOME')", SQL_NOT_ALLOWED),
    ("select error('x')", SQL_NOT_ALLOWED),
    ("pivot t1 on a using sum(b)", SQL_NOT_ALLOWED),
    ("select repeat('a', 1000000000)", SQL_NOT_ALLOWED),
    ("select * from 'f.parquet'", SQL_NOT_ALLOWED),
    ("select * from main.t1", SQL_NOT_ALLOWED),
    ("select * from memory.main.t1", SQL_NOT_ALLOWED),
    ("summarize t1", SQL_NOT_ALLOWED),
    ("describe t1", SQL_NOT_ALLOWED),
    ("select * from t1 using sample 10", SQL_NOT_ALLOWED),
    ("select * from t1 tablesample 10%", SQL_NOT_ALLOWED),
    ("select * from t1 at (version => 1)", SQL_NOT_ALLOWED),
    ("with recursive r(n) as (select 1 union all select n + 1 from r) select * from r", SQL_NOT_ALLOWED),
    ("select ?", SQL_NOT_ALLOWED),
    ("select current_setting('threads')", SQL_NOT_ALLOWED),
    ("select getvariable('x')", SQL_NOT_ALLOWED),
    ("select range(10)", SQL_NOT_ALLOWED),
    ("select * from generate_series(1, 10)", SQL_NOT_ALLOWED),
    ("select * from _s0", SQL_NOT_ALLOWED),
    ("set threads = 4", SQL_NOT_ALLOWED),
    ("create table z as select 1", SQL_NOT_ALLOWED),
    ("insert into t1 values (1)", SQL_NOT_ALLOWED),
    ("explain select 1", SQL_NOT_ALLOWED),
    ("install httpfs", SQL_NOT_ALLOWED),
    ("load httpfs", SQL_NOT_ALLOWED),
    ("select main.sum(a) from t1", SQL_NOT_ALLOWED),
    ("select list_aggregate([1], 'sum')", SQL_NOT_ALLOWED),
    ("select json_deserialize_sql('{}')", SQL_NOT_ALLOWED),
    ("select version()", SQL_NOT_ALLOWED),
    ("select random()", SQL_NOT_ALLOWED),
    ("select now()", SQL_NOT_ALLOWED),
    ("select x" * 5000, SQL_NOT_ALLOWED),
    ("select from where", SQL_INVALID),
    ("   ", SQL_INVALID),
]


@pytest.mark.parametrize("sql", ACCEPTED)
def test_accepted(sql):
    check_sql(sql, RELATIONS)


@pytest.mark.parametrize(("sql", "code"), REJECTED)
def test_rejected(sql, code):
    with pytest.raises(DatasetQueryError) as caught:
        check_sql(sql, RELATIONS)
    assert caught.value.code == code


def test_names_tables_and_functions_without_ctes():
    checked = check_sql("with x as (select a from t1) select sum(a) from x join t2 using (a)", RELATIONS)
    assert checked.tables == {"t1", "t2"}
    assert {"sum"} <= checked.functions


def test_normalized_ignores_positions():
    one = check_sql("select a from t1 order by a", RELATIONS)
    two = check_sql("select   a\nfrom t1   order by a", RELATIONS)
    assert one.normalized == two.normalized


@pytest.mark.parametrize(("sql", "ordered"), [
    ("select a from t1", False),
    ("select a from t1 limit 1", False),
    ("select a, count(*) from t1 group by a", False),
    ("select distinct a from t1", False),
    ("select a, sum(b) from t1", False),
    ("select count(*) from t1", True),
    ("select sum(b) + 1, max(a) from t1", True),
    ("select a from t1 order by a", True),
])
def test_rows_need_an_order(sql, ordered):
    checked = check_sql(sql, RELATIONS)
    if ordered:
        require_order(checked)
    else:
        with pytest.raises(DatasetQueryError):
            require_order(checked)


def test_allowlisted_functions_exist_in_the_pinned_duckdb():
    rows = duckdb.connect().execute("SELECT DISTINCT function_name FROM duckdb_functions()").fetchall()
    known = {row[0] for row in rows}
    missing = (ALLOWED_FUNCTIONS | ALLOWED_WINDOW_FUNCTIONS | TABLE_FUNCTIONS) - known
    assert not missing, sorted(missing)


@pytest.mark.parametrize("sql", ["SELECT * FROM t WHERE a = 1 '김철수'", "SELECT * FROM t WHERE '김철수' '김철수'",
                                 "SELECT '김철수 FROM t"])
def test_8_1_a_parse_error_keeps_no_literal(sql):
    """DuckDB echoes the token it stopped at, which may be a literal of the question or the data."""
    with pytest.raises(DatasetQueryError) as caught:
        check_sql(sql, ["t"])
    assert caught.value.code == SQL_INVALID and "김철수" not in caught.value.message


@pytest.mark.parametrize("tail", ["'김철수\n900101'", "'10\" 김철수'", "$$김철수$$", "$$김철수", "/* 김철수", '"김철수"',
                                  "김철수 홍길동", "12345000", "'김철수'"])
def test_8_1_a_parse_error_echoes_only_keywords_and_known_names(tail):
    with pytest.raises(DatasetQueryError) as caught:
        check_sql(f"SELECT * FROM t1 WHERE a = 1 {tail}", RELATIONS)
    message = caught.value.message
    assert caught.value.code == SQL_INVALID
    assert not any(part in message for part in ("김철수", "홍길동", "900101", "12345000")), message


@pytest.mark.parametrize(("sql", "kept"), [("SELECT * FROM t1 WHERE a = 1 AND AND 1", '"AND"'),
                                           ("SELECT * FROM t1 WHERE a = 1 t2", '"t2"'),
                                           ("SELECT * FROM t1 WHERE a = )", '")"')])
def test_8_1_a_parse_error_keeps_what_says_where_it_stopped(sql, kept):
    with pytest.raises(DatasetQueryError) as caught:
        check_sql(sql, RELATIONS)
    assert kept in caught.value.message


@pytest.mark.parametrize("sql", ["SELECT * EXCLUDE ('홍길동', '홍길동') FROM t1",
                                 'SELECT * REPLACE (1 AS "홍""길동", 2 AS "홍""길동") FROM t1',
                                 "SELECT * FROM '홍길동'", 'WITH "_홍길동" AS (SELECT 1) SELECT * FROM t1',
                                 'SELECT "홍길동"(a) FROM t1'])
def test_8_1_no_refusal_echoes_the_sql(sql):
    with pytest.raises(DatasetQueryError) as caught:
        check_sql(sql, RELATIONS)
    assert not any(part in caught.value.message for part in ("홍", "길동")), caught.value.message


def test_8_1_a_parse_error_keeps_a_known_column():
    with pytest.raises(DatasetQueryError) as caught:
        check_sql("SELECT * FROM t1 WHERE a = 1 amount", RELATIONS, ("amount",))
    assert '"amount"' in caught.value.message


@pytest.mark.parametrize(("sql", "said"), [
    ("select zz from t1", 'Referenced column "«값»" not found'),
    ("select a, count(*) from t1", 'column "a" must appear in the GROUP BY clause'),
    ("select sum(b) from t1", "'sum(VARCHAR)'"),
    ("select a + b from t1", "'+(INTEGER, VARCHAR)'"),
    ("select a from t1 where sum(a) > 1", "WHERE clause cannot contain aggregates!"),
    ("select a from t1, t2", 'Ambiguous reference to column name "a"'),
    ("select date '2020-01-01' - 'x' || 1", "best candidate function"),
    ("select a from t1 where a = (select a, b from t1)", "Subquery returns 2 columns - expected 1"),
    ("select a from t1 where row_number() over () = 1", "WHERE clause cannot contain window functions!"),
    ("select sum(row_number() over ()) from t1", "cannot contain window function calls"),
    ("select count(*) filter (where sum(a) > 0) from t1", "not allowed in FILTER"),
    ("select a from t1 group by 3", "GROUP BY term out of range"),
    ("select a from t1 union select a from t1 order by b", 'Could not ORDER BY column "b"'),
    ("select unnest(a) from t1", "not INTEGER"),
    ("select a from t1 qualify a = 1", "at least one window function"),
    ("select date '2020-01-01' between 1 and 2", "in BETWEEN clause"),
    ("select current_timestamp + 1", "TIMESTAMP WITH TIME ZONE, INTEGER_LITERAL"),
    ("select cast(1 as 홍길동)", "SQL을 해석하지 못했습니다")])
def test_8_1_a_bind_error_says_what_to_correct(sql, said):
    """On DuckDB's own messages: a new release that words one differently fails here, never echoes."""
    con = duckdb.connect()
    con.execute("CREATE TABLE u(a INT, b VARCHAR)")
    con.execute("CREATE VIEW t1 AS SELECT * FROM u")
    con.execute("CREATE VIEW t2 AS SELECT * FROM u")
    with pytest.raises(duckdb.Error) as raised:
        con.sql(sql).fetchall()
    message = mask_message(str(raised.value), names=("t1", "t2", "a", "b"))
    assert said in message and "홍길동" not in message, message


def test_8_1_a_long_argument_list_is_judged_at_once():
    """An argument list the type pattern refuses must fail without trying every way to split the names before it."""
    error = ("Binder Error: No function matches the given name and argument types "
             "'substr(" + "INTEGER, " * 40 + "x)'. You might need to add explicit type casts.")
    started = time.monotonic()
    assert "«값»" in mask_message(error) and time.monotonic() - started < 1
