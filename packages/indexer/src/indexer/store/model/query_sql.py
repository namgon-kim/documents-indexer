"""PostgreSQL translation of a compiled query plan (`query.Compiled`): every row condition, aggregate, group,
distribution and page is one parameterized statement over `{model}.dataset_rows` (values are JSONB maps of
ordinal → `TypedValue`); the meaning is `query.evaluate_rows`. Ordinals come from the dataset's own columns
(integers), never from request text; operands are bound parameters. Numbers group and sort as `numeric`
(`1` and `1.0` are one key, as in memory); unit bases are collected here and checked in `query.result_of`. Text
keys and blankness follow `query.fold` exactly (`query` module doc "Text rule"): NFKC, `btrim` of
`query.WHITESPACE`, `lower` under the builtin `pg_c_utf8` collation (Unicode simple case mapping, code point
order), so comparisons and sorts do not depend on the server locale."""
from decimal import Decimal

from indexer.contract.model import DatasetRow
from indexer.contract.query import NUMERIC_OPERATIONS, FilterOperator
from indexer.contract.values import TypedValue
from indexer.store.model.query import (
    UNCONFIRMED_BASIS,
    WHITESPACE,
    Compiled,
    Filter,
    Numbers,
    Summary,
    comparable,
    compares_numbers,
    key_columns,
)

_OPS = {FilterOperator.EQ: "=", FilterOperator.NE: "<>", FilterOperator.LT: "<", FilterOperator.LTE: "<=",
        FilterOperator.GT: ">", FilterOperator.GTE: ">="}


assert all(ord(char) <= 0xFFFF for char in WHITESPACE)
_WHITESPACE = "U&'" + "".join(f"\\{ord(char):04X}" for char in WHITESPACE) + "'"  # a literal: no request text


def _v(ordinal: int) -> str:
    return f"\"values\"->'{int(ordinal)}'"


def blank(ordinal: int) -> str:
    v = _v(ordinal)
    return (f"({v} IS NULL OR {v}->>'value_type' = 'empty' OR {v}->'value' IS NULL"
            f" OR jsonb_typeof({v}->'value') = 'null'"
            f" OR ({v}->>'value_type' = 'text' AND btrim({v}->>'value', {_WHITESPACE}) = ''))")


def num(ordinal: int) -> str:
    v = _v(ordinal)
    return (f"(CASE WHEN {v}->>'value_type' IN ('integer', 'decimal', 'percent', 'currency') AND NOT {blank(ordinal)}"
            f" THEN ({v}->>'value')::numeric * COALESCE(({v}->>'scale')::numeric, 1) END)")


def txt(ordinal: int) -> str:
    v = _v(ordinal)
    return (f"(CASE WHEN {v}->>'value_type' = 'text'"
            f" THEN lower(btrim(normalize({v}->>'value', NFKC), {_WHITESPACE}) COLLATE pg_c_utf8) END)")


def kind(ordinal: int) -> str:
    v = _v(ordinal)
    return (f"(CASE WHEN {blank(ordinal)} THEN 'empty' WHEN {v}->>'value_type' IN ('integer', 'decimal', 'percent',"
            f" 'currency') THEN 'number' ELSE {v}->>'value_type' END)")


def basis(ordinal: int) -> str:
    """`query.basis` in SQL: NULL for non-numbers, `?` unconfirmed, else the unit (`''` unitless)."""
    v = _v(ordinal)
    return (f"(CASE WHEN {num(ordinal)} IS NULL THEN NULL WHEN {v}->>'unit_state' = 'unconfirmed'"
            f" THEN '{UNCONFIRMED_BASIS}' ELSE coalesce({v}->>'unit', '') END)")


def keyed(ordinal: int) -> str:
    """Group/bucket key columns `class, nkey, key`: numbers by their numeric value, other values by text; every
    blank value has the one key (`empty`, NULL, '')."""
    v = _v(ordinal)
    return (f"{kind(ordinal)} AS class, {num(ordinal)} AS nkey,"
            f" (CASE WHEN {blank(ordinal)} THEN '' WHEN {num(ordinal)} IS NULL"
            f" THEN coalesce({txt(ordinal)}, {v}->>'value', '') END) AS key")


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
        compare = f"({v}->>'value_type' = %s AND ({v}->>'value') COLLATE pg_c_utf8 {_OPS[rule.operator]} %s)"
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


def _key(item: dict) -> tuple:
    if item["class"] == "empty":
        return ("empty", "")
    if item["class"] == "number":
        return ("number", Decimal(item["nkey"]).normalize())
    return (item["class"], str(item["key"]))


def _bases(found) -> set[str]:
    return {item for item in found or () if item is not None}


def _numbers(row: dict, prefix: str = "") -> Numbers:
    return Numbers(row[f"{prefix}n_count"] or 0, Decimal(row[f"{prefix}n_sum"] or 0), row[f"{prefix}n_min"],
                   row[f"{prefix}n_max"])


def summarize(db, conn, compiled: Compiled) -> Summary:
    cte, params = _base(compiled)
    compared = sorted({rule.ordinal for rule in compiled.filters if compares_numbers(rule)})
    keys = sorted(key_columns(compiled))
    bases = "".join(
        [f", array_agg(DISTINCT {basis(o)}) FILTER (WHERE in_range) AS f{o}" for o in compared]
        + [f", array_agg(DISTINCT {basis(o)}) FILTER (WHERE in_range AND ok) AS k{o}" for o in keys])
    read = sorted({rule.ordinal for rule in compiled.filters})
    if read:  # `Summary.unconfirmed_read`
        bases += (", coalesce(bool_or(" + " OR ".join(f"{basis(o)} = '{UNCONFIRMED_BASIS}'" for o in read)
                  + ") FILTER (WHERE in_range), FALSE) AS unconfirmed_read")
    row = db.one(conn, cte + f""" SELECT count(*) FILTER (WHERE row_kind = 'total') AS totals,
        count(*) FILTER (WHERE row_kind <> 'total' AND NOT in_range) AS hidden,
        count(*) FILTER (WHERE in_range AND NOT ok) AS filtered,
        count(*) FILTER (WHERE in_range AND ok) AS matched,
        count(*) FILTER (WHERE in_range AND ok AND row_kind = 'uncertain_total') AS uncertain{bases} FROM r""",
        params)
    spans = db.all(conn, cte + """ SELECT matched, min(source_row) AS low, max(source_row) AS high FROM (
            SELECT source_row, FALSE AS matched, source_row - row_number() OVER (ORDER BY source_row) AS g
            FROM r WHERE in_range
            UNION ALL SELECT source_row, TRUE, source_row - row_number() OVER (ORDER BY source_row) FROM m) x
        GROUP BY matched, g ORDER BY matched, low""", params)  # contiguous sheet-row runs (gaps and islands)
    summary = Summary(matched=row["matched"], total_rows=row["totals"], hidden_excluded=row["hidden"],
                      filtered=row["filtered"], uncertain_matched=row["uncertain"],
                      checked_rows=[(item["low"], item["high"]) for item in spans if not item["matched"]],
                      matched_rows=[(item["low"], item["high"]) for item in spans if item["matched"]],
                      filter_bases={o: _bases(row[f"f{o}"]) for o in compared},
                      key_bases={o: _bases(row[f"k{o}"]) for o in keys},
                      unconfirmed_read=bool(read) and row["unconfirmed_read"])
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
        found = db.one(conn, cte + f""" SELECT min(({v}->>'value') COLLATE pg_c_utf8) FILTER (WHERE {temporal}) AS low,
            max(({v}->>'value') COLLATE pg_c_utf8) FILTER (WHERE {temporal}) AS high, count(*) FILTER (WHERE {temporal}) AS n,
            count(*) FILTER (WHERE NOT {temporal}) AS missing FROM m""", params)
        summary.missing, summary.temporal_count = found["missing"], found["n"]
        summary.temporal = (found["low"], found["high"]) if found["n"] else None
    elif column is not None and operation == "distribution":
        rows = db.all(conn, cte + f""" SELECT {keyed(column)},
            (array_agg({_v(column)} ORDER BY row_index))[1] AS sample, count(*) AS n
            FROM m GROUP BY 1, 2, 3""", params)
        summary.buckets = [(_key(item), TypedValue.model_validate(item["sample"])
                            if item["sample"] else None, item["n"]) for item in rows]
    if compiled.group is not None:
        group = compiled.group
        value = num(column) if column is not None and operation in NUMERIC_OPERATIONS else "NULL::numeric"
        if column is not None and operation in NUMERIC_OPERATIONS:
            value = f"(CASE WHEN {_v(column)}->>'formula_value_state' = 'not_calculated' THEN NULL ELSE {value} END)"
        rows = db.all(conn, cte + f""" SELECT {keyed(group)},
            (array_agg({_v(group)} ORDER BY row_index))[1] AS sample, count(*) AS n,
            count({value}) AS n_count, sum({value}) AS n_sum, min({value}) AS n_min, max({value}) AS n_max
            FROM m GROUP BY 1, 2, 3""", params)
        summary.groups = [(_key(item), TypedValue.model_validate(item["sample"])
                           if item["sample"] else None, item["n"], _numbers(item)) for item in rows]
    if operation == "rows":
        order = []
        for ordinal, descending in compiled.sort:
            direction = "DESC" if descending else "ASC"
            # Strings compare by code point (`pg_c_utf8`, as Python does in memory), not the server's collation.
            # A blank value has no further key: blanks tie and keep row order, as in memory.
            def unless_blank(expression: str, ordinal: int = ordinal) -> str:
                return f"(CASE WHEN {blank(ordinal)} THEN NULL ELSE {expression} END)"
            other_value = f"(CASE WHEN {kind(ordinal)} NOT IN ('number', 'text') THEN {_v(ordinal)}->>'value' END)"
            other = f"{unless_blank(other_value)} COLLATE pg_c_utf8 {direction}"  # numbers and text tie as in memory
            order += [f"{blank(ordinal)} ASC", f"{unless_blank(kind(ordinal))} COLLATE pg_c_utf8 {direction}",
                      f"{unless_blank(num(ordinal))} {direction}",
                      f"{unless_blank(txt(ordinal))} {direction}", other]
        order.append("row_index ASC")
        rows = db.all(conn, cte + f""" SELECT row_index, source_row, row_kind, hidden, "values" FROM m
            ORDER BY {', '.join(order)} OFFSET %s LIMIT %s""", [*params, compiled.start, compiled.limit + 1])
        summary.rows = [DatasetRow(row_index=item["row_index"], values=item["values"], source_row=item["source_row"],
                                   row_kind=item["row_kind"], hidden=item["hidden"]) for item in rows]
    return summary
