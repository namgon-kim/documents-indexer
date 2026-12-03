"""Lineage of a query result (design §8.2), computed in the same run by rewriting the SQL's AST.

- One table view, no aggregate, no DISTINCT: each result row comes from one source row — `_row` is added
  (`row`).
- One table view with GROUP BY or aggregates (HAVING, window functions over groups allowed): each result row is
  computed from the rows of its group — up to `MAX_GROUP_ROWS` of their `_row` and their count are added
  (`group`).
- Anything else (joins, CTEs, subqueries in FROM, set operations, DISTINCT): the tables it read (`table`).

The added items go at the end of the select list, so positions the SQL uses (`ORDER BY 1`) keep their meaning.
The fragments come from DuckDB's own serialization of a template query, so the rewritten AST is one DuckDB reads.
"""
import json
import threading
from dataclasses import dataclass
from typing import Any

import duckdb

from indexer.datasets.sql_functions import AGGREGATES

MAX_GROUP_ROWS = 2000
ROW = "__lineage_row"
ROWS = "__lineage_rows"
COUNT = "__lineage_count"
INTERNAL = frozenset({ROW, ROWS, COUNT})
_local = threading.local()


def _con() -> duckdb.DuckDBPyConnection:
    con = getattr(_local, "con", None)
    if con is None:
        con = _local.con = duckdb.connect(":memory:", config={"enable_external_access": False, "threads": 1})
    return con


def _serialize(sql: str) -> dict:
    return json.loads(_con().execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()[0])


def _template() -> list[dict]:
    found = getattr(_local, "template", None)
    if found is None:
        tree = _serialize(f"SELECT _row AS {ROW}, array_slice(list(_row ORDER BY _row), 1, {MAX_GROUP_ROWS}) AS {ROWS}, "
                          f"count(*) AS {COUNT} FROM t")
        found = _local.template = tree["statements"][0]["node"]["select_list"]
    return found


@dataclass(frozen=True)
class LineagePlan:
    level: str                 # row / group / table
    sql: str                   # the SQL to run (rewritten for row and group)
    main: str | None           # the view the rows come from
    added: tuple[str, ...] = ()  # the result columns the rewrite appended


def plan(sql: str, views: dict[str, str]) -> LineagePlan:
    """`views`: view name → alias of the table it belongs to."""
    tree = _serialize(sql)
    node = tree["statements"][0]["node"]
    source = node.get("from_table") or {}
    if (node.get("type") != "SELECT_NODE" or (node.get("cte_map") or {}).get("map")
            or source.get("type") != "BASE_TABLE" or str(source.get("table_name", "")).lower() not in views
            or any(modifier.get("type") == "DISTINCT_MODIFIER" for modifier in node.get("modifiers") or ())
            or any(_star_columns(item) for item in node.get("select_list") or ())):
        return LineagePlan("table", sql, None)
    main = str(source["table_name"]).lower()
    template = _template()
    grouped = bool(node.get("group_expressions") or node.get("group_sets")) or _aggregates(node.get("select_list"))
    if grouped:
        node["select_list"] = list(node["select_list"]) + [template[1], template[2]]
        level, added = "group", (ROWS, COUNT)
    else:
        node["select_list"] = list(node["select_list"]) + [template[0]]
        level, added = "row", (ROW,)
    rewritten = _con().execute("SELECT json_deserialize_sql(?::VARCHAR)", [json.dumps(tree)]).fetchone()[0]
    return LineagePlan(level, rewritten, main, added)


def _star_columns(item: dict) -> bool:
    """`COLUMNS(...)` stars expand to several items whose positions the rewrite cannot keep track of."""
    return item.get("class") == "STAR" and bool(item.get("columns"))


def _aggregates(node: Any) -> bool:
    if isinstance(node, list):
        return any(_aggregates(item) for item in node)
    if not isinstance(node, dict):
        return False
    if node.get("class") in {"SUBQUERY", "WINDOW"}:
        return False
    if node.get("class") == "FUNCTION" and str(node.get("function_name", "")).lower() in AGGREGATES:
        return True
    return any(_aggregates(value) for value in node.values())
