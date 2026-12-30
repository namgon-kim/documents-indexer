"""Allowlist validation of model-written SQL (design §7.3).

The SQL is parsed by the pinned DuckDB (`extract_statements` and `json_serialize_sql`, the SQL bound as a
parameter, nothing executed) and its whole AST is walked: query nodes, table references, expression classes and
function names must be on the allowlists, and an unknown node is refused. The query process (`sandbox`) is the
second line: it holds only the tables of the request, in memory, with file access, extensions and configuration
locked.
"""
import json
import threading
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Any

import duckdb

from indexer.datasets.errors import SQL_INVALID, SQL_NOT_ALLOWED, DatasetQueryError
from indexer.datasets.masking import MASK, mask_message
from indexer.datasets.sql_functions import (
    AGGREGATES,
    ALLOWED_FUNCTIONS,
    ALLOWED_WINDOW_FUNCTIONS,
    TABLE_FUNCTIONS,
)

MAX_SQL_CHARS = 20_000

QUERY_NODES = frozenset({"SELECT_NODE", "SET_OPERATION_NODE"})
TABLE_REFS = frozenset({"BASE_TABLE", "JOIN", "SUBQUERY", "TABLE_FUNCTION", "EXPRESSION_LIST", "EMPTY", "PIVOT"})
MODIFIERS = frozenset({"ORDER_MODIFIER", "LIMIT_MODIFIER", "LIMIT_PERCENT_MODIFIER", "DISTINCT_MODIFIER"})
ORDER_TYPES = frozenset({"ORDER_DEFAULT", "ASCENDING", "DESCENDING", "INVALID"})
EXPRESSION_CLASSES = frozenset({
    "BETWEEN", "CASE", "CAST", "COLLATE", "COLUMN_REF", "COMPARISON", "CONJUNCTION", "CONSTANT", "FUNCTION",
    "LAMBDA", "LAMBDA_REF", "OPERATOR", "POSITIONAL_REFERENCE", "STAR", "SUBQUERY", "TYPE", "WINDOW",
})
_LOCATION_KEYS = frozenset({"query_location", "query_location_length"})


@dataclass(frozen=True)
class CheckedSql:
    sql: str
    normalized: str               # canonical AST without source positions (design §7.5 `query_hash` input)
    tables: frozenset[str]        # relation names it reads (lower case), CTE names excluded
    functions: frozenset[str]
    ordered: bool                 # the outermost query has ORDER BY
    single_row: bool              # an aggregate without GROUP BY: at most one row


_local = threading.local()


def _parser() -> duckdb.DuckDBPyConnection:
    """A connection with no data, used only to parse; one per thread (connections are not thread safe)."""
    con = getattr(_local, "con", None)
    if con is None:
        con = _local.con = duckdb.connect(":memory:", config={
            "enable_external_access": False, "autoinstall_known_extensions": False,
            "autoload_known_extensions": False, "threads": 1})
    return con


def check_sql(sql: str, relations: Collection[str], names: Collection[str] = ()) -> CheckedSql:
    """Validate `sql` against the allowlists; `relations` are the names the query process provides, `names` their
    column names (an error message may keep them).

    Raises `DatasetQueryError` with `SQL_INVALID` (does not parse) or `SQL_NOT_ALLOWED` (outside the
    allowlist). Messages name the construct, never a value."""
    if not sql or not sql.strip():
        raise DatasetQueryError(SQL_INVALID, "SQL이 비어 있습니다.")
    if len(sql) > MAX_SQL_CHARS:
        raise DatasetQueryError(SQL_NOT_ALLOWED, f"SQL은 {MAX_SQL_CHARS}자 이하여야 합니다.")
    con = _parser()
    known = (*relations, *names)
    try:
        statements = con.extract_statements(sql)
    except duckdb.Error as error:
        raise DatasetQueryError(SQL_INVALID, _parse_message(str(error), known)) from None
    if len(statements) != 1:
        raise DatasetQueryError(SQL_NOT_ALLOWED, "SELECT 문 하나만 실행할 수 있습니다.")
    if statements[0].type != duckdb.StatementType.SELECT:
        raise DatasetQueryError(SQL_NOT_ALLOWED, "SELECT 문만 실행할 수 있습니다.")
    tree = json.loads(con.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()[0])
    if tree.get("error"):
        if tree.get("error_type") == "parser":
            raise DatasetQueryError(SQL_INVALID, _parse_message(tree.get("error_message", ""), known))
        raise DatasetQueryError(SQL_NOT_ALLOWED, "이 형태의 SELECT는 허용되지 않습니다(동적 PIVOT 등).")
    if len(tree.get("statements") or ()) != 1:
        raise DatasetQueryError(SQL_NOT_ALLOWED, "SELECT 문 하나만 실행할 수 있습니다.")
    root = tree["statements"][0]["node"]
    walker = _Walker({name.lower() for name in relations})
    try:
        walker.visit(root)
    except RecursionError:
        raise DatasetQueryError(SQL_NOT_ALLOWED, "식이 너무 깊습니다. 질의를 나눠 쓰세요.") from None
    normalized = json.dumps(_strip_locations(root), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return CheckedSql(sql=sql, normalized=normalized, tables=frozenset(walker.base_tables - walker.ctes),
                      functions=frozenset(walker.functions), ordered=_ordered(root),
                      single_row=_single_row(root))


def _parse_message(message: str, names: Collection[str]) -> str:
    keywords = [row[0] for row in _parser().execute("SELECT keyword_name FROM duckdb_keywords()").fetchall()]
    return "SQL 구문 오류: " + mask_message(message, names=(*names, *keywords))


def _duckdb_function(name: str) -> bool:
    return _parser().execute("SELECT count(*) FROM duckdb_functions() WHERE function_name = ?",
                             [name]).fetchone()[0] > 0


class _Walker:
    def __init__(self, allowed: set[str]):
        self.allowed = allowed
        self.base_tables: set[str] = set()
        self.ctes: set[str] = set()
        self.functions: set[str] = set()
        self._scopes: list[set[str]] = []  # CTE names visible where the walk is (innermost last)

    def visit(self, node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                self.visit(item)
            return
        if not isinstance(node, dict):
            return
        if node.get("sample") is not None:
            raise DatasetQueryError(SQL_NOT_ALLOWED, "표본 추출(USING SAMPLE, TABLESAMPLE)은 허용되지 않습니다.")
        if node.get("at_clause") is not None:
            raise DatasetQueryError(SQL_NOT_ALLOWED, "AT 절은 허용되지 않습니다.")
        if "class" in node:
            self._expression(node)
        elif isinstance(node.get("type"), str):
            self._typed(node)
        entries = (node.get("cte_map") or {}).get("map") or () if isinstance(node.get("cte_map"), dict) else ()
        scope: set[str] = set()
        self._scopes.append(scope)
        try:
            for entry in entries:  # a CTE sees the CTEs defined before it, never itself
                name = str(entry["key"]).lower()
                if name.startswith("_") or name in self.allowed:
                    raise DatasetQueryError(SQL_NOT_ALLOWED, "CTE 이름은 밑줄로 시작하거나 표 이름과 같을 수 없습니다.")
                self.visit(entry["value"])
                scope.add(name)
                self.ctes.add(name)
            for key, value in node.items():
                if key != "cte_map":
                    self.visit(value)
        finally:
            self._scopes.pop()

    def _visible(self, name: str) -> bool:
        return name in self.allowed or any(name in scope for scope in self._scopes)

    def _expression(self, node: dict) -> None:
        kind = node["class"]
        if kind not in EXPRESSION_CLASSES:
            raise DatasetQueryError(SQL_NOT_ALLOWED, f"허용되지 않는 식입니다: {kind}")
        if kind in {"FUNCTION", "WINDOW"}:
            if node.get("schema") or node.get("catalog"):
                raise DatasetQueryError(SQL_NOT_ALLOWED, "스키마로 한정한 함수는 허용되지 않습니다.")
            name = str(node.get("function_name", "")).lower()
            allowed = ALLOWED_FUNCTIONS if kind == "FUNCTION" else ALLOWED_WINDOW_FUNCTIONS
            if name not in allowed:
                shown = name if _duckdb_function(name) else MASK
                raise DatasetQueryError(SQL_NOT_ALLOWED, f"허용되지 않는 함수입니다: {shown}")
            self.functions.add(name)

    def _typed(self, node: dict) -> None:
        kind = node["type"]
        if kind in QUERY_NODES or kind in MODIFIERS or kind in ORDER_TYPES:
            return
        if kind not in TABLE_REFS:
            raise DatasetQueryError(SQL_NOT_ALLOWED, f"허용되지 않는 구문입니다: {kind}")
        if kind == "BASE_TABLE":
            path = (node.get("qualified_name") or {}).get("path") or [node.get("table_name")]
            if node.get("schema_name") or node.get("catalog_name") or len(path) != 1:
                raise DatasetQueryError(SQL_NOT_ALLOWED, "스키마로 한정한 표는 허용되지 않습니다.")
            name = str(node.get("table_name", "")).lower()
            if not self._visible(name):
                # the name is the model's text (it may be a quoted value): say what can be read instead
                raise DatasetQueryError(SQL_NOT_ALLOWED,
                                        f"알 수 없는 표입니다. 쓸 수 있는 표: {', '.join(sorted(self.allowed))}")
            self.base_tables.add(name)
        elif kind == "TABLE_FUNCTION":
            function = node.get("function") or {}
            if str(function.get("function_name", "")).lower() not in TABLE_FUNCTIONS:
                raise DatasetQueryError(SQL_NOT_ALLOWED, "표 함수는 unnest만 허용됩니다.")


def _strip_locations(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _strip_locations(value) for key, value in node.items() if key not in _LOCATION_KEYS}
    if isinstance(node, list):
        return [_strip_locations(item) for item in node]
    return node


def _ordered(root: dict) -> bool:
    return any(modifier.get("type") == "ORDER_MODIFIER" for modifier in root.get("modifiers") or ())


def _single_row(root: dict) -> bool:
    """A SELECT of aggregates without GROUP BY returns at most one row. `LIMIT 1` alone does not count: which
    row it keeps is undefined without ORDER BY."""
    if root.get("type") != "SELECT_NODE":
        return False
    if root.get("group_expressions") or root.get("group_sets"):
        return False
    if any(modifier.get("type") == "DISTINCT_MODIFIER" for modifier in root.get("modifiers") or ()):
        return False
    select = root.get("select_list") or ()
    return bool(select) and all(_aggregated(expression) for expression in select)


def _aggregated(expression: dict) -> bool:
    """The expression is a constant or built only from aggregates (no bare column, no set-returning call)."""
    if expression.get("class") == "CONSTANT":
        return True
    found = list(_top_functions(expression))
    if any(name == "unnest" for name in found):
        return False
    return any(name in AGGREGATES for name in found) and not _bare_column(expression)


def _top_functions(node: Any) -> Iterator[str]:
    if isinstance(node, list):
        for item in node:
            yield from _top_functions(item)
    elif isinstance(node, dict):
        if node.get("class") in {"SUBQUERY", "WINDOW"}:
            return
        if node.get("class") == "FUNCTION":
            yield str(node.get("function_name", "")).lower()
        for value in node.values():
            yield from _top_functions(value)


def _bare_column(node: Any) -> bool:
    """A column reference outside every aggregate call."""
    if isinstance(node, list):
        return any(_bare_column(item) for item in node)
    if not isinstance(node, dict):
        return False
    if node.get("class") in {"SUBQUERY", "WINDOW", "STAR"}:
        return node.get("class") == "STAR"
    if node.get("class") == "FUNCTION" and str(node.get("function_name", "")).lower() in AGGREGATES:
        return False
    if node.get("class") == "COLUMN_REF":
        return True
    return any(_bare_column(value) for value in node.values())


def require_order(checked: CheckedSql) -> None:
    """Design §7.6: a query that can return several rows must say their order."""
    if not checked.ordered and not checked.single_row:
        raise DatasetQueryError(SQL_NOT_ALLOWED,
                                "여러 행을 돌려줄 수 있는 질의는 ORDER BY로 순서를 정해야 합니다.")


def condition_literals(sql: str) -> list[str]:
    """The literal values the SQL's conditions (WHERE, HAVING, QUALIFY, join conditions) compare with: what the
    query was asked about, never a result value (claims bind them as conditions)."""
    try:
        tree = json.loads(_parser().execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()[0])
    except duckdb.Error:
        return []
    if tree.get("error"):
        return []
    found: list[str] = []

    def constants(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                constants(item)
        elif isinstance(node, dict):
            if node.get("class") == "CONSTANT":
                literal = node.get("literal") or {}
                if literal.get("text") is not None and str(literal["text"]) not in found:
                    found.append(str(literal["text"]))
            for value in node.values():
                constants(value)

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for key in ("where_clause", "having", "qualify", "condition"):
                if node.get(key) is not None:
                    constants(node[key])
            for value in node.values():
                walk(value)

    walk(tree.get("statements") or [])
    return found[:50]
