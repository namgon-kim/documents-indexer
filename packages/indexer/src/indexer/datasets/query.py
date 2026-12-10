"""Running a model-written query over table datasets (design §7–§9).

`QueryService.run` takes the tables the caller already resolved and checked (snapshot visibility and access are
the tool's: `tools.query`), validates the SQL, adds lineage, runs it in a query process, types the result and
derives its warnings. An empty result (or an aggregate over no row) whose conditions name text values is checked once more: each literal the
SQL compares a text column with is looked up, and literals no row holds come back with similar stored values
(`unmatched_values`, `filter_value_not_found`); conditions that cannot be checked this way leave the empty result
unverified (`empty_result_unverified`). A result whose numbers have no confirmed unit carries the row-header values of
the rows it read (`row_headers`): what the numbers are and the unit a row states are the model's judgment.
"""
import json
import re
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import pyarrow as pa
from pyarrow import ipc

from indexer.contract.base import canonical_hash
from indexer.contract.datasets import TableDataset
from indexer.contract.model import Element
from indexer.contract.query import (
    AMBIGUOUS_TOTAL_ROWS,
    APPROXIMATE,
    DEGRADED_CELLS_USED,
    EMPTY_RESULT_UNVERIFIED,
    FILTER_VALUE_NOT_FOUND,
    FORMULA_CACHED,
    MIXED_UNITS,
    STRUCTURE_INFERRED,
    TRUNCATED,
    UNCONFIRMED_UNIT,
    VALUES_EXCLUDED,
    Lineage,
    ResultColumn,
    RowHeaderValues,
    RowLineage,
    TableQueryResult,
    TableUse,
)
from indexer.contract.values import ElementRange, ElementRef, QualityStatus, RowRange, TypedValue, ValueType
from indexer.datasets import lineage as lineage_module
from indexer.datasets.errors import SQL_NOT_ALLOWED, DatasetQueryError
from indexer.datasets.pool import QueryPool
from indexer.datasets.sandbox import QueryJob, QueryLimits, QueryOutput, SourceFile
from indexer.datasets.sql_check import CheckedSql, check_sql, require_order
from indexer.datasets.views import TableViews, ViewColumn, quote, table_views
from indexer.store.objects.interface import ObjectStore, local_file
from indexer.tables.layers import SYSTEM_NAMES

MAX_RANGES = 200
SIMILAR_VALUES = 10
HEADER_ROLES = frozenset({"row_header", "header_level", "key"})  # columns whose values name what a row's numbers are
MAX_HEADER_ROWS = 2000         # source rows whose row headers are read for one result
MAX_HEADER_COMBINATIONS = 200  # distinct row-header combinations read
MAX_HEADER_VALUES = 20         # values kept per row-header column
_UNIT_KEEPING = frozenset({"sum", "min", "max", "avg", "mean", "median", "any_value", "arbitrary", "first", "last",
                           "mode", "quantile", "quantile_cont", "quantile_disc", "fsum", "sumkahan", "kahan_sum",
                           "round", "abs", "ceil", "floor", "trunc", "coalesce", "max_by", "min_by"})
_UNITLESS = frozenset({"count", "count_star", "count_if", "countif", "approx_count_distinct", "row_number", "rank",
                       "dense_rank", "ntile", "percent_rank", "cume_dist"})


@dataclass(frozen=True)
class QueryTarget:
    alias: str
    ref: ElementRef          # the whole element
    element: Element
    dataset: TableDataset


CELL_LAYOUT = "t__cell_layout"  # the system-only view of a cells layer (`QueryService.read_cells`)


class QueryService:
    def __init__(self, objects: ObjectStore, pool: QueryPool, limits: QueryLimits | None = None):
        self.objects, self.pool, self.limits = objects, pool, limits or QueryLimits()

    def run(self, targets: Sequence[QueryTarget], sql: str, interpretation: str) -> TableQueryResult:
        tables = [table_views(target.alias, target.dataset, index) for index, target in enumerate(targets)]
        by_view = {name: table.alias for table in tables for name in table.names}
        checked = check_sql(sql, by_view)
        require_order(checked)
        plan = lineage_module.plan(sql, by_view)
        tables = [_needed(table, checked.tables) for table in tables]
        with ExitStack() as stack:
            sources = self._sources(stack, tables)
            output = self._run(sources, tables, plan.sql)
            frame = ipc.open_stream(output.arrow_ipc).read_all()
            empty_check = None
            if output.row_count == 0 or _no_input_rows(plan, frame):
                empty_check = self._empty_result(stack, sources, tables, checked)
            result = self._result(targets, tables, checked, plan, output, frame, interpretation, empty_check)
            headers = self._row_headers(sources, tables, result)
        return result.model_copy(update={"row_headers": headers}) if headers else result

    # --- execution ------------------------------------------------------------------------------------------

    def _sources(self, stack: ExitStack, tables: Sequence[TableViews]) -> list[SourceFile]:
        sources = []
        for table in tables:
            for file in table.dataset.files:
                name = table.records if file.layer == "records" else table.cells
                if name is None:
                    continue
                path = stack.enter_context(local_file(self.objects, file.object_key))
                sources.append(SourceFile(name, str(path)))
        return sources

    def _run(self, sources: list[SourceFile], tables: Sequence[TableViews], sql: str) -> QueryOutput:
        views = tuple(view for table in tables for view in table.views)
        names = tuple(name for table in tables for name in table.columns)
        return self.pool.run(QueryJob(sources=tuple(sources), views=views, sql=sql, limits=self.limits, names=names))

    def read_cells(self, dataset: TableDataset, statements: Sequence[str]) -> list[list[tuple]]:
        """System reads of a dataset's cells layer with what the model's views leave out: `CELL_LAYOUT` (each cell's
        position, spans, shown text, stored value and header mark), a view only these jobs get — model SQL never
        names it (`run` builds the model's views alone). Only the cells layer is loaded (`_needed`): a read of the
        source cells neither fetches nor depends on the records layer. Each statement is fixed text and integers
        written by the caller; one sandbox job per statement, in order."""
        table = _needed(table_views("t", dataset, 0), frozenset({"t__cells"}))
        if not table.dataset.files:
            # not a query the caller can rewrite (6.9 codes): every ready dataset has its cells layer (2.5.8)
            raise ValueError("the dataset has no cells layer")
        layout = (CELL_LAYOUT, f"SELECT r AS _row, c AS col, row_span, col_span, text, raw, header FROM {table.cells}")
        with ExitStack() as stack:
            sources = self._sources(stack, [table])
            found = []
            for sql in statements:
                job = QueryJob(sources=tuple(sources), views=(*table.views, layout), sql=sql, limits=self.limits,
                               require_order=False)
                frame = ipc.open_stream(self.pool.run(job).arrow_ipc).read_all()
                found.append([tuple(row.values()) for row in frame.to_pylist()])
            return found

    def _probe(self, sources, tables, sql: str) -> list[tuple]:
        job = QueryJob(sources=tuple(sources), views=tuple(view for table in tables for view in table.views),
                       sql=sql, limits=self.limits, require_order=False)
        frame = ipc.open_stream(self.pool.run(job).arrow_ipc).read_all()
        return [tuple(row.values()) for row in frame.to_pylist()]

    # --- row headers of the rows read ---------------------------------------------------------------------

    def _row_headers(self, sources, tables, result: TableQueryResult) -> list[RowHeaderValues] | None:
        """Only when a number of the result has no confirmed unit: the row-header values (labels, a unit column,
        the column heads of a cross table) of the source rows the result read, so the model can tell what the
        numbers are and in which unit. The parser decides nothing about them (design §9.4: judgment is the
        model's)."""
        if result.lineage.level == "table" or not result.lineage.rows or not result.unitless:
            return None
        alias = next((item.alias for result_row in result.lineage.rows for item in result_row), None)
        table = next((table for table in tables if table.alias == alias), None)
        view = f"{alias}__all"
        if table is None or view not in table.names:
            return None
        heads = [name for name, column in table.columns.items()
                 if column.info is not None and column.info.role in HEADER_ROLES]
        rows: set[int] = set()
        for result_row in result.lineage.rows:
            for item in result_row:
                for span in item.ranges:
                    rows.update(range(span.start_row, min(span.end_row, span.start_row + MAX_HEADER_ROWS) + 1))
        if not heads or not rows:
            return None
        chosen = sorted(rows)[:MAX_HEADER_ROWS]
        found = self._probe(sources, tables, (
            f"SELECT DISTINCT {', '.join(quote(name) for name in heads)} FROM {view} "
            f"WHERE _row IN ({', '.join(str(row) for row in chosen)}) "
            f"ORDER BY {', '.join(str(index + 1) for index in range(len(heads)))} LIMIT {MAX_HEADER_COMBINATIONS + 1}"))
        cut = len(found) > MAX_HEADER_COMBINATIONS or len(chosen) < len(rows) or not all(
            item.complete for result_row in result.lineage.rows for item in result_row)
        values = []
        for index, name in enumerate(heads):
            seen = list(dict.fromkeys(str(row[index]) for row in found[:MAX_HEADER_COMBINATIONS]
                                      if row[index] is not None and str(row[index]).strip()))
            if seen:
                values.append(RowHeaderValues(column=name, values=seen[:MAX_HEADER_VALUES],
                                              complete=not cut and len(seen) <= MAX_HEADER_VALUES))
        return values or None

    # --- empty results --------------------------------------------------------------------------------------

    def _empty_result(self, stack, sources, tables, checked: CheckedSql) -> tuple[list[dict], bool]:
        """(literals no row holds with similar values, whether every condition could be checked)."""
        tree = json.loads(checked.normalized)
        where = tree.get("where_clause")
        source = tree.get("from_table") or {}
        other = tree.get("having") is not None or tree.get("qualify") is not None or source.get("type") == "JOIN"
        if where is None:
            return [], not other  # an empty result of HAVING, QUALIFY or a join condition cannot be checked here
        if source.get("type") != "BASE_TABLE":
            return [], False
        view = str(source.get("table_name", "")).lower()
        table = next((table for table in tables if view in table.names), None)
        if table is None:
            return [], False
        literals, complete = _literals(where)
        complete = complete and not other
        unmatched = []
        for column, value, mode in literals:
            if column not in {name.lower() for name in table.columns}:
                complete = False
                continue
            name = next(name for name in table.columns if name.lower() == column)
            pattern = mode in ("like", "ilike")
            # the condition's own comparison (a case-sensitive LIKE stays case-sensitive): a value that differs
            # only in case is then reported with its stored spelling among the similar values
            text = f"CAST({quote(name)} AS VARCHAR)"
            condition = {"like": f"{text} LIKE {_literal(value)}",
                         "ilike": f"{text} ILIKE {_literal(value)}",
                         "contains": f"contains({text}, {_literal(value)})",
                         "folded": f"lower({text}) = lower({_literal(value)})",
                         "equal": f"{quote(name)} = {_literal(value)}"}[mode]
            found = self._probe(sources, tables, f"SELECT count(*) FROM {view} WHERE {condition}")
            if found and found[0][0]:
                continue
            core = value.strip("%_") if pattern else value
            similar = self._probe(sources, tables, (
                f"SELECT DISTINCT {quote(name)} FROM {view} WHERE {quote(name)} IS NOT NULL AND "
                f"(contains(lower({text}), lower({_literal(core)})) OR "
                f"contains(lower({_literal(core)}), lower({text})) OR "
                f"jaro_winkler_similarity(lower({text}), lower({_literal(core)})) >= 0.85) "
                f"ORDER BY 1 LIMIT {SIMILAR_VALUES}"))
            unmatched.append({"column": name, "value": value, "similar_values": [str(row[0]) for row in similar]})
        return unmatched, complete

    # --- result ---------------------------------------------------------------------------------------------

    def _result(self, targets, tables, checked: CheckedSql, plan, output: QueryOutput, frame: pa.Table,
                interpretation: str, empty_check) -> TableQueryResult:
        names = frame.column_names
        internal = len(names) - (len(plan.added) if plan.level != "table" else 0)
        user = list(range(internal))
        tree = json.loads(checked.normalized)
        columns = _readable([self._column(frame.schema.field(index), index, tree, tables) for index in user],
                            {name for table in tables for name in table.columns})
        # by position: a result may name two columns alike (`SELECT a, a`)
        values = [frame.column(index).to_pylist() for index in range(len(names))]
        records = [{name: values[index][row] for index, name in enumerate(names) if index >= internal}
                   for row in range(frame.num_rows)]
        rows = [[_typed(values[index][row], frame.schema.field(index).type) for index in user]
                for row in range(frame.num_rows)]
        by_alias = {target.alias: target for target in targets}
        main = next((table.alias for table in tables if plan.main in table.names), None)
        lineage = self._lineage(plan, records, main)
        read = sorted({alias for alias in (by_view_alias(tables, name) for name in checked.tables) if alias})
        warnings = self._warnings(tables, by_alias, read, checked, columns, lineage, output, empty_check, main)
        uses = []
        for alias in read:
            target = by_alias[alias]
            known = {name.lower() for name in _views_of(tables, alias).columns}
            named = sorted(name for name in _column_refs(tree) if name in known)
            uses.append(TableUse(alias=alias, target=target.ref, dataset_id=target.dataset.dataset_id,
                                 content_hash=target.dataset.content_hash or "", columns=named))
        query_hash = canonical_hash({"sql": checked.normalized,
                                     "tables": {use.alias: use.content_hash for use in uses}})
        source_ranges, checked_ranges = _ranges(by_alias, read, lineage)
        unmatched = empty_check[0] if empty_check else None
        return TableQueryResult(
            query_hash=query_hash, sql=checked.sql, interpretation=interpretation, tables=uses, columns=columns,
            rows=rows, row_count=output.row_count, truncated=output.truncated, exhaustive=not output.truncated,
            lineage=lineage, warnings=warnings, unmatched_values=unmatched or None, source_ranges=source_ranges,
            checked_ranges=checked_ranges)

    def _column(self, field: pa.Field, index: int, tree: dict, tables) -> ResultColumn:
        value_type, sql_type, approximate = _arrow_kind(field.type)
        if field.name in SYSTEM_NAMES:
            return ResultColumn(name=field.name, sql_type=sql_type, value_type=value_type,
                                unit_state="not_applicable")
        source = _source_column(tree, index, field.name, tables)
        unit = unit_state = None
        origin = None
        if source is not None:
            alias, column, function = source
            origin = f"{alias}.{column.name}" if column.info is not None else None
            if function in _UNITLESS:
                unit_state = "not_applicable"
            elif column.info is not None and column.info.sql_type.startswith("DECIMAL"):
                unit, unit_state = column.unit, column.unit_state or "unconfirmed"
        elif value_type in (ValueType.INTEGER, ValueType.DECIMAL):
            unit_state = "unconfirmed"
        return ResultColumn(name=field.name, sql_type=sql_type, value_type=value_type, approximate=approximate,
                            unit=unit, unit_state=unit_state, source=origin)

    def _lineage(self, plan, records: list[dict], main: str | None) -> Lineage:
        if plan.level == "table" or main is None:
            return Lineage(level="table")
        rows = []
        for record in records:
            if plan.level == "row":
                value = record.get(lineage_module.ROW)
                found = [int(value)] if value is not None else []
                count = len(found)
            else:
                found = [int(item) for item in record.get(lineage_module.ROWS) or () if item is not None]
                count = int(record.get(lineage_module.COUNT) or 0)
            ranges = _compress(found)
            complete = count == len(found) and len(ranges) <= MAX_RANGES
            rows.append([RowLineage(alias=main, ranges=ranges[:MAX_RANGES], row_count=count, complete=complete)])
        return Lineage(level=plan.level, rows=rows)

    def _warnings(self, tables, by_alias, read, checked, columns, lineage: Lineage, output, empty_check,
                  main) -> list[str]:
        warnings: list[str] = []
        refs = _column_refs(json.loads(checked.normalized))
        used = [table for table in tables if table.alias in read]
        if output.truncated:
            warnings.append(TRUNCATED)
        if any(by_alias[table.alias].element.quality_status not in (QualityStatus.ACCEPTED,
                                                                    QualityStatus.USER_VERIFIED) for table in used):
            warnings.append(DEGRADED_CELLS_USED)
        uncertain = {table.alias: set(table.dataset.uncertain_total_rows) for table in used
                     if table.dataset.uncertain_total_rows and table.alias in {
                         by_view_alias(tables, name) for name in checked.tables if not name.endswith("__all")}}
        if uncertain and (lineage.level == "table" or lineage.rows is None or any(
                _covers(item.ranges, uncertain.get(item.alias, ())) for result_row in lineage.rows
                for item in result_row)):
            warnings.append(AMBIGUOUS_TOTAL_ROWS)
        named = [column for table in used for name, column in table.columns.items() if name.lower() in refs]
        if any(column.info is not None and column.info.unparsed_count and column.info.sql_type != "VARCHAR"
               for column in named):
            warnings.append(VALUES_EXCLUDED)
        if any(column.info is not None and column.info.mixed_units for column in named) or _mixed(
                json.loads(checked.normalized), {name.lower(): column for table in used
                                                  for name, column in table.columns.items()}):
            warnings.append(MIXED_UNITS)
        if empty_check is not None:
            unmatched, complete = empty_check
            if unmatched:
                warnings.append(FILTER_VALUE_NOT_FOUND)
            elif not complete:
                warnings.append(EMPTY_RESULT_UNVERIFIED)
        if any(column.unit_state == "unconfirmed" and column.value_type in (ValueType.INTEGER, ValueType.DECIMAL)
               for column in columns):
            warnings.append(UNCONFIRMED_UNIT)
        if any(table.dataset.structure_state == "inferred" for table in used):
            warnings.append(STRUCTURE_INFERRED)
        if any(table.dataset.formula_cells for table in used):
            warnings.append(FORMULA_CACHED)
        if any(column.approximate for column in columns):
            warnings.append(APPROXIMATE)
        return warnings


# --- helpers ----------------------------------------------------------------------------------------------------


_LABELS = {"sum": "합계", "avg": "평균", "mean": "평균", "min": "최소", "max": "최대", "count": "건수",
           "median": "중앙값"}
_AGGREGATE_NAME = re.compile(r'^(?P<function>[a-z_]+)\((?P<distinct>distinct )?'
                             r'(?:"(?P<quoted>(?:[^"]|"")+)"|(?P<column>[^"()]+))\)$', re.IGNORECASE)


def _label(name: str) -> str:
    """A readable name for a result column DuckDB named after its expression (`sum("금액")` → `금액 합계`,
    `count_star()` → `건수`); other expressions lose DuckDB's identifier quotes and outer parentheses. A column
    the SQL named itself (an alias, a view column) keeps its name."""
    if name == "count_star()":
        return "건수"
    found = _AGGREGATE_NAME.match(name)
    column = (found["quoted"].replace('""', '"') if found and found["quoted"] else
              (found["column"] or "").strip() if found else "")
    if found and found["function"].lower() in _LABELS and column and column != "*":
        label = _LABELS[found["function"].lower()]
        if found["distinct"]:
            label = "고유 " + label
        return f"{column} {label}"
    if '"' not in name and "count_star()" not in name and not (name.startswith("(") and name.endswith(")")):
        return name
    text = name.replace("count_star()", "count(*)").replace('"', "")
    while text.startswith("(") and text.endswith(")") and _balanced(text[1:-1]):
        text = text[1:-1]
    return text


def _balanced(text: str) -> bool:
    depth = 0
    for char in text:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            return False
    return depth == 0


def _readable(columns: list[ResultColumn], known: set[str]) -> list[ResultColumn]:
    """Result columns under readable, distinct names (the names the answer and its evidence show); `known`: the
    view column names, kept as they are."""
    seen: set[str] = set()
    result = []
    for column in columns:
        base = column.name if column.name in SYSTEM_NAMES or column.name in known else _label(column.name)
        name, index = base, 2
        while name.casefold() in seen:
            name, index = f"{base} #{index}", index + 1
        seen.add(name.casefold())
        result.append(column if name == column.name else column.model_copy(update={"name": name}))
    return result


def _needed(table: TableViews, read: frozenset[str]) -> TableViews:
    """The views and layers of a table the SQL reads: the records layer for `t`/`t__all`, the cells layer for
    `t__cells` (a large table's cells layer is many times its records)."""
    cells = f"{table.alias}__cells" in read
    records = bool({table.alias, f"{table.alias}__all"} & read)
    views = tuple(view for view in table.views if (view[0] == f"{table.alias}__cells" and cells)
                  or (view[0] != f"{table.alias}__cells" and records))
    dataset = table.dataset.model_copy(update={"files": [file for file in table.dataset.files
                                                         if (file.layer == "cells" and cells)
                                                         or (file.layer == "records" and records)]})
    return replace(table, views=views, dataset=dataset)


def _no_input_rows(plan, frame: pa.Table) -> bool:
    """An aggregate whose conditions kept no row (`count(*)` of nothing is one row of 0): checked like an empty
    result, so a condition naming no stored value is not answered as 0."""
    if plan.level != "group" or lineage_module.COUNT not in frame.column_names or frame.num_rows == 0:
        return False
    return all(not count for count in frame.column(lineage_module.COUNT).to_pylist())


def by_view_alias(tables: Sequence[TableViews], view: str) -> str | None:
    return next((table.alias for table in tables if view in table.names), None)


def _views_of(tables: Sequence[TableViews], alias: str) -> TableViews:
    return next(table for table in tables if table.alias == alias)


def _covers(ranges: Sequence[RowRange], rows) -> bool:
    return any(item.start_row <= row <= item.end_row for row in rows for item in ranges)


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _compress(rows: list[int]) -> list[RowRange]:
    ranges: list[RowRange] = []
    for row in sorted(set(rows)):
        if ranges and ranges[-1].end_row == row - 1:
            ranges[-1] = RowRange(start_row=ranges[-1].start_row, end_row=row)
        else:
            ranges.append(RowRange(start_row=row, end_row=row))
    return ranges


def _ranges(by_alias, read, lineage: Lineage) -> tuple[list[ElementRef], list[ElementRef]]:
    checked = [by_alias[alias].ref for alias in read]
    if lineage.level == "table" or not lineage.rows:
        return checked, checked
    lineage_aliases = {item.alias for result_row in lineage.rows for item in result_row}
    others = [by_alias[alias].ref for alias in read if alias not in lineage_aliases]  # read in a subquery
    found: dict[str, list[RowRange]] = {}
    for result_row in lineage.rows:
        for item in result_row:
            found.setdefault(item.alias, []).extend(item.ranges)
    sources = []
    for alias, ranges in found.items():
        merged = _compress([row for item in ranges for row in range(item.start_row, item.end_row + 1)]) \
            if sum(item.end_row - item.start_row + 1 for item in ranges) <= 100_000 else ranges
        for item in merged[:MAX_RANGES]:
            sources.append(by_alias[alias].ref.model_copy(update={"range": ElementRange(kind="row_range",
                                                                                       row_range=item)}))
    return (sources + others) or checked, checked


def _arrow_kind(kind: pa.DataType) -> tuple[ValueType, str, bool]:
    if pa.types.is_decimal(kind):
        value_type = ValueType.INTEGER if kind.scale == 0 else ValueType.DECIMAL
        return value_type, f"DECIMAL({kind.precision},{kind.scale})", False
    if pa.types.is_integer(kind):
        return ValueType.INTEGER, "BIGINT", False
    if pa.types.is_floating(kind):
        return ValueType.DECIMAL, "DOUBLE", True
    if pa.types.is_boolean(kind):
        return ValueType.BOOLEAN, "BOOLEAN", False
    if pa.types.is_date(kind):
        return ValueType.DATE, "DATE", False
    if pa.types.is_timestamp(kind):
        return ValueType.DATETIME, "TIMESTAMP", False
    if pa.types.is_time(kind):
        return ValueType.TIME, "TIME", False
    if pa.types.is_string(kind) or pa.types.is_large_string(kind):
        return ValueType.TEXT, "VARCHAR", False
    return ValueType.TEXT, str(kind), False


def _typed(value: Any, kind: pa.DataType) -> TypedValue:
    if value is None:
        return TypedValue(raw=None, value=None, value_type=ValueType.EMPTY)
    if isinstance(value, bool):
        return TypedValue(raw=str(value).lower(), value=value, value_type=ValueType.BOOLEAN)
    if isinstance(value, Decimal):
        # the zeros the SQL type's scale adds (`DECIMAL(38,12)` of the cells layer, a unit scale applied) are not
        # part of the number: `3500000.000000000000` is shown as `3500000`
        number = value.normalize() if value else Decimal(0)
        text = f"{number:f}"
        return TypedValue(raw=text, value=number,
                          value_type=ValueType.DECIMAL if "." in text else ValueType.INTEGER)
    if isinstance(value, int):
        return TypedValue(raw=str(value), value=Decimal(value), value_type=ValueType.INTEGER)
    if isinstance(value, float):
        number = Decimal(repr(value))
        return TypedValue(raw=repr(value), value=number, value_type=ValueType.DECIMAL)
    if isinstance(value, datetime):
        return TypedValue(raw=value.isoformat(), value=value.isoformat(), value_type=ValueType.DATETIME)
    if isinstance(value, date):
        return TypedValue(raw=value.isoformat(), value=value.isoformat(), value_type=ValueType.DATE)
    if isinstance(value, time):
        return TypedValue(raw=value.isoformat(), value=value.isoformat(), value_type=ValueType.TIME)
    if isinstance(value, (list, dict)):
        text = json.dumps(value, ensure_ascii=False, default=str)
        return TypedValue(raw=text, value=text, value_type=ValueType.TEXT)
    return TypedValue(raw=str(value), value=str(value), value_type=ValueType.TEXT, normalized_text=str(value).strip())


def _args(node: dict) -> list[dict]:
    """The arguments of a function node (`arguments[].expression` in DuckDB 2.0, `children` before)."""
    arguments = node.get("arguments")
    if arguments:
        return [argument.get("expression") for argument in arguments if isinstance(argument, dict)]
    return list(node.get("children") or [])


def _column_refs(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, list):
        for item in node:
            found |= _column_refs(item)
    elif isinstance(node, dict):
        if node.get("class") == "COLUMN_REF" and node.get("column_names"):
            found.add(str(node["column_names"][-1]).lower())
        for value in node.values():
            found |= _column_refs(value)
    return found


def _source_column(tree: dict, index: int, name: str, tables) -> tuple[str, ViewColumn, str | None] | None:
    """The view column a result column is (or aggregates), with the function applied to it."""
    items = tree.get("select_list") or []
    expression = None
    if tree.get("type") == "SELECT_NODE" and not any(item.get("class") == "STAR" for item in items) \
            and index < len(items):
        expression = items[index]
    candidates = {(table.alias, column_name.lower()): column for table in tables
                  for column_name, column in table.columns.items()}
    view = str((tree.get("from_table") or {}).get("table_name", "")).lower()
    alias = by_view_alias(tables, view)
    if expression is None:
        column = candidates.get((alias, name.lower())) if alias else None
        return (alias, column, None) if column else None
    function = None
    while expression.get("class") == "FUNCTION" and len(_args(expression)) == 1:
        name_of = str(expression.get("function_name", "")).lower()
        if name_of not in _UNIT_KEEPING and name_of not in _UNITLESS:
            return None
        function = function or name_of
        expression = _args(expression)[0]
    if expression.get("class") == "FUNCTION" and str(expression.get("function_name", "")).lower() in _UNITLESS:
        return (alias, ViewColumn(name, None), "count") if alias else None
    if expression.get("class") != "COLUMN_REF":
        return None
    column = candidates.get((alias, str(expression["column_names"][-1]).lower())) if alias else None
    return (alias, column, function) if column else None


def _mixed(tree: Any, columns: dict[str, ViewColumn]) -> bool:
    """`+`, `-` or a comparison between columns of different confirmed units."""
    if isinstance(tree, list):
        return any(_mixed(item, columns) for item in tree)
    if not isinstance(tree, dict):
        return False
    operator = tree.get("function_name") if tree.get("class") == "FUNCTION" else \
        tree.get("type") if tree.get("class") == "COMPARISON" else None
    if operator in {"+", "-"} or (operator or "").startswith("COMPARE_"):
        operands = _args(tree) or [tree.get("left"), tree.get("right")]
        units = set()
        for operand in operands:
            if isinstance(operand, dict) and operand.get("class") == "COLUMN_REF":
                column = columns.get(str(operand["column_names"][-1]).lower())
                if column is not None and column.unit_state == "confirmed" and column.unit:
                    units.add(column.unit)
        if len(units) > 1:
            return True
    return any(_mixed(value, columns) for value in tree.values())


def _literals(where: dict) -> tuple[list[tuple[str, str, str]], bool]:
    """(column, text literal, mode: equal / folded / like / ilike / contains) of the conditions that compare a
    column with a text value, and whether every condition is of that kind (AND/OR of them)."""
    found: list[tuple[str, str, str]] = []
    complete = True

    def text(node) -> str | None:
        if isinstance(node, dict) and node.get("class") == "CONSTANT":
            literal = node.get("literal") or {}
            if literal.get("kind") == "STRING" and literal.get("text") is not None:
                return str(literal["text"])
            value = node.get("value") or {}  # older serializations
            if (value.get("type") or {}).get("id") == "VARCHAR" and not value.get("is_null"):
                return str(value.get("value"))
        return None

    folded: set[int] = set()

    def column(node) -> str | None:
        if isinstance(node, dict) and node.get("class") == "FUNCTION" and \
                str(node.get("function_name", "")).lower() in {"lower", "upper", "trim", "lcase", "ucase"} and \
                len(_args(node)) == 1:
            folded.add(id(node))
            node = _args(node)[0]
        if isinstance(node, dict) and node.get("class") == "COLUMN_REF":
            return str(node["column_names"][-1]).lower()
        return None

    def mode(*nodes) -> str:
        return "folded" if any(id(node) in folded for node in nodes) else "equal"

    def walk(node) -> None:
        nonlocal complete
        kind = node.get("class")
        if kind == "CONJUNCTION":
            for child in node.get("children") or ():
                walk(child)
            return
        if kind == "COMPARISON" and node.get("type") == "COMPARE_EQUAL":
            left, right = node.get("left"), node.get("right")
            name, value = column(left) or column(right), text(right) or text(left)
            if name and value is not None:
                found.append((name, value, mode(left, right)))
                return
        if kind == "OPERATOR" and node.get("type") == "COMPARE_IN":
            children = node.get("children") or []
            name = column(children[0]) if children else None
            values = [text(child) for child in children[1:]]
            if name and values and all(value is not None for value in values):
                found.extend((name, value, mode(children[0])) for value in values)
                return
        modes = {"~~": "like", "~~*": "ilike", "contains": "contains"}
        if kind == "FUNCTION" and str(node.get("function_name", "")).lower() in modes:
            children = _args(node)
            if len(children) == 2 and column(children[0]) and text(children[1]) is not None:
                found.append((column(children[0]), text(children[1]),
                              modes[str(node["function_name"]).lower()]))
                return
        complete = False

    walk(where)
    return found, complete


def not_allowed(message: str) -> DatasetQueryError:
    return DatasetQueryError(SQL_NOT_ALLOWED, message)
