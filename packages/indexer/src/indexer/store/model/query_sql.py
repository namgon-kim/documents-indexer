"""PostgreSQL translation of a compiled query plan (`query.Compiled`): every row condition, aggregate, group,
distribution and page is one parameterized statement over `{model}.dataset_rows` (values are JSONB maps of
ordinal → `TypedValue`); the meaning is `query.evaluate_rows`. Ordinals come from the dataset's own columns
(integers), never from request text; operands are bound parameters."""
from decimal import Decimal

from indexer.contract.model import DatasetRow
from indexer.contract.query import NUMERIC_OPERATIONS, FilterOperator
from indexer.contract.values import TypedValue
from indexer.store.model.query import Compiled, Filter, Numbers, Summary, comparable

_OPS = {FilterOperator.EQ: "=", FilterOperator.NE: "<>", FilterOperator.LT: "<", FilterOperator.LTE: "<=",
        FilterOperator.GT: ">", FilterOperator.GTE: ">="}


def _v(ordinal: int) -> str:
    return f"\"values\"->'{int(ordinal)}'"


def blank(ordinal: int) -> str:
    v = _v(ordinal)
    return (f"({v} IS NULL OR {v}->>'value_type' = 'empty' OR {v}->'value' IS NULL"
            f" OR jsonb_typeof({v}->'value') = 'null'"
            f" OR ({v}->>'value_type' = 'text' AND btrim({v}->>'value') = ''))")


def num(ordinal: int) -> str:
    v = _v(ordinal)
    return (f"(CASE WHEN {v}->>'value_type' IN ('integer', 'decimal', 'percent', 'currency') AND NOT {blank(ordinal)}"
            f" THEN ({v}->>'value')::numeric * COALESCE(({v}->>'scale')::numeric, 1) END)")


def txt(ordinal: int) -> str:
    v = _v(ordinal)
    return f"(CASE WHEN {v}->>'value_type' = 'text' THEN lower(normalize(btrim({v}->>'value'), NFKC)) END)"


def kind(ordinal: int) -> str:
    v = _v(ordinal)
    return (f"(CASE WHEN {blank(ordinal)} THEN 'empty' WHEN {v}->>'value_type' IN ('integer', 'decimal', 'percent',"
            f" 'currency') THEN 'number' ELSE {v}->>'value_type' END)")


def condition(rule: Filter) -> tuple[str, list]:
    if rule.operator == FilterOperator.IS_BLANK:
        return blank(rule.ordinal), []
    if rule.operator == FilterOperator.NOT_BLANK:
        return f"NOT {blank(rule.ordinal)}", []
    expected = comparable(rule.value)
    v = _v(rule.ordinal)
    if expected is None:
        compare, params = "FALSE", []
    elif rule.operator == FilterOperator.CONTAINS:
        compare, params = (f"strpos({txt(rule.ordinal)}, %s) > 0", [expected[1]]) if expected[0] == "text" \
            else ("FALSE", [])
    elif expected[0] == "number":
        compare, params = f"{num(rule.ordinal)} {_OPS[rule.operator]} %s", [expected[1]]
    elif expected[0] == "text":
        compare, params = f"{txt(rule.ordinal)} {_OPS[rule.operator]} %s", [expected[1]]
    elif expected[0] == "boolean":
        compare, params = ((f"({v}->>'value_type' = 'boolean' AND ({v}->>'value')::boolean {_OPS[rule.operator]} %s)",
                            [expected[1]]) if rule.operator in (FilterOperator.EQ, FilterOperator.NE)
                           else ("FALSE", []))
    else:
        compare = f"({v}->>'value_type' = %s AND ({v}->>'value') {_OPS[rule.operator]} %s)"
        params = [expected[0], expected[1]]
    return f"(CASE WHEN {blank(rule.ordinal)} THEN %s ELSE COALESCE({compare}, FALSE) END)", [rule.include_blanks,
                                                                                            *params]


def _base(compiled: Compiled) -> tuple[str, list]:
    """CTE `r`: every row with `in_range` and `ok` (all filters)."""
    parts, params = [], []
    for rule in compiled.filters:
        text, values = condition(rule)
        parts.append(text)
        params += values
    ok = " AND ".join(parts) or "TRUE"
    return (f"""WITH r AS (SELECT row_index, source_row, row_kind, hidden, "values",
        (row_kind <> 'total' AND (%s OR NOT hidden)) AS in_range, ({ok}) AS ok
        FROM {{model}}.dataset_rows WHERE dataset_id = %s), m AS (SELECT * FROM r WHERE in_range AND ok)""",
            [compiled.include_hidden, *params, compiled.dataset.dataset_id])


def _key(class_: str, value) -> tuple:
    if class_ == "empty":
        return ("empty", "")
    if class_ == "number":
        return ("number", Decimal(value).normalize())
    return (class_, str(value))


def _numbers(row: dict, prefix: str = "") -> Numbers:
    return Numbers(row[f"{prefix}n_count"] or 0, Decimal(row[f"{prefix}n_sum"] or 0), row[f"{prefix}n_min"],
                   row[f"{prefix}n_max"])


def summarize(db, conn, compiled: Compiled) -> Summary:
    cte, params = _base(compiled)
    row = db.one(conn, cte + """ SELECT count(*) FILTER (WHERE row_kind = 'total') AS totals,
        count(*) FILTER (WHERE row_kind <> 'total' AND NOT in_range) AS hidden,
        count(*) FILTER (WHERE in_range AND NOT ok) AS filtered,
        count(*) FILTER (WHERE in_range AND ok) AS matched,
        count(*) FILTER (WHERE in_range AND ok AND row_kind = 'uncertain_total') AS uncertain,
        min(row_index) FILTER (WHERE in_range AND ok) AS first_row,
        max(row_index) FILTER (WHERE in_range AND ok) AS last_row FROM r""", params)
    summary = Summary(matched=row["matched"], total_rows=row["totals"], hidden_excluded=row["hidden"],
                      filtered=row["filtered"], uncertain_matched=row["uncertain"], first_row=row["first_row"],
                      last_row=row["last_row"])
    operation, column = compiled.plan.operation, compiled.column
    if column is not None and operation in NUMERIC_OPERATIONS:
        v = _v(column)
        found = db.one(conn, cte + f""" SELECT
            count(*) FILTER (WHERE {v}->>'formula_value_state' = 'not_calculated') AS not_calculated,
            count(*) FILTER (WHERE {v}->>'formula_value_state' = 'not_calculated' OR {num(column)} IS NULL) AS missing,
            count(*) FILTER (WHERE {num(column)} IS NOT NULL AND {v}->>'unit_state' = 'unconfirmed'
                             AND {v}->>'formula_value_state' IS DISTINCT FROM 'not_calculated') AS unconfirmed,
            array_agg(DISTINCT coalesce({v}->>'unit', '')) FILTER (WHERE {num(column)} IS NOT NULL
                AND {v}->>'formula_value_state' IS DISTINCT FROM 'not_calculated') AS units,
            count(n) AS n_count, sum(n) AS n_sum, min(n) AS n_min, max(n) AS n_max
            FROM (SELECT *, CASE WHEN {v}->>'formula_value_state' = 'not_calculated' THEN NULL
                  ELSE {num(column)} END AS n FROM m) x""", params)
        summary.not_calculated, summary.missing = found["not_calculated"], found["missing"]
        summary.unconfirmed = found["unconfirmed"]
        summary.units = {unit or None for unit in found["units"] or ()}
        summary.numbers = _numbers(found)
    elif column is not None and operation == "date_range":
        v = _v(column)
        temporal = f"(NOT {blank(column)} AND {v}->>'value_type' IN ('date', 'datetime'))"
        found = db.one(conn, cte + f""" SELECT min({v}->>'value') FILTER (WHERE {temporal}) AS low,
            max({v}->>'value') FILTER (WHERE {temporal}) AS high, count(*) FILTER (WHERE {temporal}) AS n,
            count(*) FILTER (WHERE NOT {temporal}) AS missing FROM m""", params)
        summary.missing, summary.temporal_count = found["missing"], found["n"]
        summary.temporal = (found["low"], found["high"]) if found["n"] else None
    elif column is not None and operation == "distribution":
        rows = db.all(conn, cte + f""" SELECT {kind(column)} AS class,
            coalesce({num(column)}::text, {txt(column)}, {_v(column)}->>'value', '') AS key,
            (array_agg({_v(column)} ORDER BY row_index))[1] AS sample, count(*) AS n
            FROM m GROUP BY 1, 2""", params)
        summary.buckets = [(_key(item["class"], item["key"]), TypedValue.model_validate(item["sample"])
                            if item["sample"] else None, item["n"]) for item in rows]
    if compiled.group is not None:
        group = compiled.group
        value = num(column) if column is not None and operation in NUMERIC_OPERATIONS else "NULL::numeric"
        if column is not None and operation in NUMERIC_OPERATIONS:
            value = f"(CASE WHEN {_v(column)}->>'formula_value_state' = 'not_calculated' THEN NULL ELSE {value} END)"
        rows = db.all(conn, cte + f""" SELECT {kind(group)} AS class,
            coalesce({num(group)}::text, {txt(group)}, {_v(group)}->>'value', '') AS key,
            (array_agg({_v(group)} ORDER BY row_index))[1] AS sample, count(*) AS n,
            count({value}) AS n_count, sum({value}) AS n_sum, min({value}) AS n_min, max({value}) AS n_max
            FROM m GROUP BY 1, 2""", params)
        summary.groups = [(_key(item["class"], item["key"]), TypedValue.model_validate(item["sample"])
                           if item["sample"] else None, item["n"], _numbers(item)) for item in rows]
    if operation == "rows":
        order = []
        for ordinal, descending in compiled.sort:
            direction = "DESC" if descending else "ASC"
            order += [f"{blank(ordinal)} ASC", f"{kind(ordinal)} {direction}", f"{num(ordinal)} {direction}",
                      f"{txt(ordinal)} {direction}", f"({_v(ordinal)}->>'value') {direction}"]
        order.append("row_index ASC")
        rows = db.all(conn, cte + f""" SELECT row_index, source_row, row_kind, hidden, "values" FROM m
            ORDER BY {', '.join(order)} OFFSET %s LIMIT %s""", [*params, compiled.start, compiled.limit + 1])
        summary.rows = [DatasetRow(row_index=item["row_index"], values=item["values"], source_row=item["source_row"],
                                   row_kind=item["row_kind"], hidden=item["hidden"]) for item in rows]
    return summary
