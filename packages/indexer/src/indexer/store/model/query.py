"""`DatasetStore.execute` (contract 6.5, 4.5; plan P-17 storage side): plan checks and the meaning of each
operation, shared by the memory evaluator and the PostgreSQL SQL builder.

Semantics (from the PoC `xlsx_query`, restated over typed dataset rows):
- Rows in range: every row except confirmed totals (`row_kind = total`, always excluded) and, unless
  `include_hidden_rows` (default true), hidden rows. `uncertain_total` rows stay in range with the
  `ambiguous_total_rows` warning when matched.
- Filters (AND): a blank value (missing, `empty`, blank text) passes a comparison only with `blanks = include`;
  `is_blank`/`not_blank` test blankness. Numbers compare as `value × scale` (percentages as ratios), text by its
  key (`fold`), ordered by code point (`contains` is a substring test), dates and times as ISO strings of the
  same type, booleans with `eq`/`ne` only. A value of another type does not match.
- Text rule, one for both stores (PostgreSQL 17 computes it exactly — checked over every code point): the key is
  NFKC, then trimmed of `WHITESPACE` (the characters `str.isspace` accepts, given to `btrim` explicitly), then
  lowercased by the Unicode simple case mapping (`lower(… COLLATE pg_c_utf8)`, independent of the server
  locale; Python's `str.lower` per character, with the one full-mapping exception U+0130 → `i`). Not
  `casefold`: PostgreSQL 17 has no full case folding, so `ß` and `ss` are different keys in both stores. A text
  value is blank when only `WHITESPACE` remains after trimming; every blank value has the one `empty` key.
- Unit basis (6.5 "수치 분포 및 수치 그룹·필터·정렬"): numbers are compared only on one unit basis — their unit
  or none (`unit_state = not_applicable`: identifiers and years, see `ingestion.datasets`). A numeric filter
  checks every numeric value of its column in range (and the operand's unit when it carries one; a unitless
  operand takes the column's basis); `group_by`, numeric `distribution` and `sort` keys check the matched rows.
  Different bases fail `UNIT_MISMATCH`. A number whose unit is `unconfirmed` (none stated in the source) compares
  as written — among numbers without a stated unit and with a unitless operand — and fails `QUERY_AMBIGUOUS`
  only next to numbers of a known unit (user decision, 2026-12-03: whether a column has a unit is not guessed).
- Numeric aggregates use `value × scale` of numeric cells. Numbers without a stated unit aggregate as written into
  a result whose unit is `unconfirmed`, with the `unconfirmed_unit` warning (the answer states no unit); mixed
  with numbers of a known unit, or with a `target_unit`, they fail `QUERY_AMBIGUOUS`; confirmed values with
  different units fail `UNIT_MISMATCH`. Blank or non-numeric values count as missing; formulas without a stored result count as
  missing with `formula_not_calculated`. An empty set has no value (never 0); `count` may be 0.
- `distribution` and `group_by` keys are the typed values (numbers by `value × scale`, so `1` and `1.0` are one
  key); groups and buckets are ordered by row count, then key.
- `rows` are ordered by `sort` keys (equal keys tie), then by row index; pages continue through a cursor bound to
  the plan hash and the snapshot (no offset cap on the cursor path), or by `offset` (≤ 5000).
- Joins (`ApprovedJoin`, `MappedJoin`) and grid tables (`representation = grid`) are not executed here yet:
  `CAPABILITY_UNAVAILABLE`.
- Ranges (1.2 `CheckedRange` as `ElementRef` with a 2.5.2 `CellRange`) are in table coordinates (`coordinates`:
  a row by its `source_row`, a column by its `source_column`, row 0 = the table's first sheet row, header
  included — never the dataset `row_index`): `checked_ranges` are the cells the plan read — filter columns over every row in range (an empty
  match still names them), operation columns (`column`, `group_by`, `sort`) over the matched rows, and for
  `rows` the projected columns of the returned page. `source_ranges` are the cells the result depends on: the
  operation columns over the matched rows (`count`: its filter columns), the returned page for `rows`. Rows are
  given as contiguous table-row runs (excluded hidden or total rows split them), columns as contiguous
  table-column runs; a range covering every column is a `row_range`,
  which is also the input of a `count` that reads no cell (the rows in range themselves). Unrelated columns and
  rows are never named (plan P-17).
"""
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from indexer.contract.base import canonical_hash
from indexer.contract.model import Dataset, DatasetRow
from indexer.contract.query import (
    NUMERIC_OPERATIONS,
    Bucket,
    ColumnRef,
    FilterOperator,
    Group,
    QueryPlan,
    QueryResult,
    QueryWarning,
    ResultUnit,
)
from indexer.contract.values import (
    CellRange,
    Continuation,
    ElementRange,
    ElementRef,
    RowRange,
    TypedValue,
    ValueType,
    as_percent,
)
from indexer.store.base import decode_cursor, encode_cursor
from indexer.store.errors import store_error
from indexer.store.model.coordinates import sheet_row_to_table, table_column, table_origin

NUMERIC_TYPES = frozenset({ValueType.INTEGER, ValueType.DECIMAL, ValueType.PERCENT, ValueType.CURRENCY})
TEMPORAL_TYPES = frozenset({ValueType.DATE, ValueType.DATETIME, ValueType.TIME})
DEFAULT_LIMIT = 100


WHITESPACE = "".join(chr(code) for code in range(0x110000) if chr(code).isspace())
_SIMPLE_LOWER = {"\u0130": "i"}  # the only character whose full lowercase (SpecialCasing) differs from the simple


def fold(text: str) -> str:
    """The text comparison key (module doc "Text rule"); the PostgreSQL form is `query_sql.txt`."""
    trimmed = unicodedata.normalize("NFKC", text).strip(WHITESPACE)
    return "".join(_SIMPLE_LOWER.get(char) or char.lower() for char in trimmed)


@dataclass(frozen=True)
class Filter:
    ordinal: int
    operator: FilterOperator
    value: TypedValue | None
    include_blanks: bool


@dataclass(frozen=True)
class Compiled:
    plan: QueryPlan
    dataset: Dataset
    column: int | None
    group: int | None
    filters: tuple[Filter, ...]
    include_hidden: bool
    sort: tuple[tuple[int, bool], ...]  # (ordinal, descending)
    start: int
    limit: int
    plan_hash: str
    binding: str


def resolve(dataset: Dataset, ref: ColumnRef) -> int:
    """6.5 `ColumnRef`: every given field must name the same single column, else `QUERY_AMBIGUOUS`."""
    if ref.side not in (None, "left"):
        raise store_error("CAPABILITY_UNAVAILABLE", "joined tables are not queried yet")
    found: set[int] | None = None
    for ordinals in (
            None if ref.column_index is None else {c.ordinal for c in dataset.columns if c.ordinal == ref.column_index},
            None if ref.source_column is None else {c.ordinal for c in dataset.columns
                                                    if c.source_column == ref.source_column},
            None if ref.column_name is None else {c.ordinal for c in dataset.columns
                                                  if fold(c.name) == fold(ref.column_name)},
            None if ref.axis_path is None else {c.ordinal for c in dataset.columns
                                                if [fold(part) for part in c.name.split(" > ")]
                                                == [fold(part) for part in ref.axis_path]}):
        if ordinals is None:
            continue
        found = ordinals if found is None else found & ordinals
        if len(ordinals) != 1:
            raise store_error("QUERY_AMBIGUOUS", "the column reference does not name exactly one column")
    if not found:
        raise store_error("QUERY_AMBIGUOUS", "the column reference fields name different or no columns")
    return next(iter(found))


def compile_plan(plan: QueryPlan, dataset: Dataset, snapshot_id: str) -> Compiled:
    if plan.join is not None:
        raise store_error("CAPABILITY_UNAVAILABLE", "joined queries are not executed yet")
    if plan.aggregate_unit not in (None, "auto"):
        raise store_error("INVALID_REQUEST", "aggregate_unit applies to joined queries")
    hashed = plan.to_contract()
    for key in ("cursor", "offset", "limit"):
        hashed.pop(key, None)
    plan_hash = canonical_hash({"plan": hashed, "generation": dataset.generation, "dataset": dataset.dataset_id})
    binding = canonical_hash({"plan_hash": plan_hash, "snapshot": snapshot_id, "limit": plan.limit})
    start = plan.offset or 0
    if plan.cursor is not None:
        start = int(decode_cursor(plan.cursor, binding) or 0)
    return Compiled(
        plan=plan, dataset=dataset, column=resolve(dataset, plan.column) if plan.column else None,
        group=resolve(dataset, plan.group_by) if plan.group_by else None,
        filters=tuple(Filter(resolve(dataset, rule.column), rule.operator,
                             as_percent(rule.value) if rule.value is not None else None, rule.blanks == "include")
                      for rule in plan.filters or ()),
        include_hidden=plan.include_hidden_rows is not False,
        sort=tuple((resolve(dataset, key.column), key.direction == "desc") for key in plan.sort or ()),
        start=start, limit=plan.limit or DEFAULT_LIMIT, plan_hash=plan_hash, binding=binding)


# --- row-level meaning ----------------------------------------------------------------------------------------


def is_blank(value: TypedValue | None) -> bool:
    return (value is None or value.value_type == ValueType.EMPTY or value.value is None
            or (value.value_type == ValueType.TEXT and not str(value.value).strip(WHITESPACE)))


def number(value: TypedValue) -> Decimal:
    return Decimal(str(value.value)) * (value.scale or Decimal(1))


def comparable(value: TypedValue) -> tuple[str, object] | None:
    kind = ValueType(value.value_type)
    if kind in NUMERIC_TYPES:
        return "number", number(value)
    if kind in TEMPORAL_TYPES:
        return kind.value, str(value.value)
    if kind == ValueType.BOOLEAN:
        return "boolean", bool(value.value)
    if kind == ValueType.TEXT:
        return "text", fold(str(value.value))
    return None


UNCONFIRMED_BASIS = "?"


def basis(value: TypedValue | None) -> str | None:
    """The unit basis of a numeric value (`""` unitless, the unit, `?` unconfirmed); None for other values. The
    PostgreSQL form is `query_sql.basis`."""
    if is_blank(value) or ValueType(value.value_type) not in NUMERIC_TYPES:
        return None
    if value.unit_state == "unconfirmed":
        return UNCONFIRMED_BASIS
    return value.unit or ""


def compares_numbers(rule: Filter) -> bool:
    """A filter whose outcome depends on the unit: an order or equality test against a numeric operand other than
    zero. A unit only scales a number by a positive factor, so a test against zero (`> 0`, `= 0` …) holds the same
    in every unit and needs no confirmed unit."""
    return (rule.operator not in (FilterOperator.IS_BLANK, FilterOperator.NOT_BLANK, FilterOperator.CONTAINS)
            and rule.value is not None and ValueType(rule.value.value_type) in NUMERIC_TYPES
            and not _is_zero(rule.value))


def _is_zero(value: TypedValue) -> bool:
    try:
        return Decimal(str(value.value)) == 0
    except (InvalidOperation, ValueError, TypeError):
        return False


def key_columns(compiled: "Compiled") -> set[int]:
    """Columns whose numbers are compared with each other: `group_by`, numeric `distribution`, `rows` sort keys."""
    keyed = {compiled.group} if compiled.group is not None else set()
    if compiled.plan.operation == "distribution" and compiled.column is not None:
        keyed.add(compiled.column)
    if compiled.plan.operation == "rows":
        keyed.update(ordinal for ordinal, _ in compiled.sort)
    return keyed


def one_basis(found: set[str]) -> None:
    """6.5: numbers compared together share one basis. Numbers without a stated unit (`?`) compare as written,
    among themselves or with a unitless operand; with numbers of a known unit they are `QUERY_AMBIGUOUS`."""
    if UNCONFIRMED_BASIS in found and len(found) > 1:
        raise store_error("QUERY_AMBIGUOUS",
                          "numbers without a stated unit cannot be compared with numbers of a known unit (6.5)")
    if len(found) > 1:
        raise store_error("UNIT_MISMATCH", "numbers with different units cannot be compared (6.5)")


def runs(indexes: Iterable[int]) -> list[tuple[int, int]]:
    """Ascending indexes → contiguous (first, last) runs."""
    found: list[list[int]] = []
    for index in sorted(indexes):
        if found and found[-1][1] + 1 == index:
            found[-1][1] = index
        else:
            found.append([index, index])
    return [(first, last) for first, last in found]


def passes(rule: Filter, value: TypedValue | None) -> bool:
    if rule.operator == FilterOperator.IS_BLANK:
        return is_blank(value)
    if rule.operator == FilterOperator.NOT_BLANK:
        return not is_blank(value)
    if is_blank(value):
        return rule.include_blanks
    actual, expected = comparable(value), comparable(rule.value)
    if actual is None or expected is None or actual[0] != expected[0]:
        return False
    left, right = actual[1], expected[1]
    if rule.operator == FilterOperator.CONTAINS:
        return actual[0] == "text" and right in left
    if actual[0] == "boolean" and rule.operator not in (FilterOperator.EQ, FilterOperator.NE):
        return False
    return {FilterOperator.EQ: left == right, FilterOperator.NE: left != right, FilterOperator.LT: left < right,
            FilterOperator.LTE: left <= right, FilterOperator.GT: left > right,
            FilterOperator.GTE: left >= right}[rule.operator]


def key_of(value: TypedValue | None) -> tuple:
    """Group/bucket identity of a value: its comparable form (blank values share one key)."""
    if is_blank(value):
        return ("empty", "")
    found = comparable(value)
    if found is not None and found[0] == "number":
        return "number", found[1].normalize()
    return found if found is not None else (str(value.value_type), str(value.value))


def _key_value(key: tuple, sample: TypedValue | None) -> TypedValue:
    if key[0] == "empty" or sample is None:
        return TypedValue(raw=None, value=None, value_type=ValueType.EMPTY)
    return sample


# --- evaluation ---------------------------------------------------------------------------------------------


@dataclass
class Numbers:
    count: int = 0
    total: Decimal = Decimal(0)
    low: Decimal | None = None
    high: Decimal | None = None

    def add(self, value: Decimal) -> None:
        self.count += 1
        self.total += value
        self.low = value if self.low is None else min(self.low, value)
        self.high = value if self.high is None else max(self.high, value)


@dataclass
class Summary:
    """What the store computed for a compiled plan (memory: Python over rows; PostgreSQL: SQL aggregates)."""
    matched: int = 0
    total_rows: int = 0
    hidden_excluded: int = 0
    filtered: int = 0
    uncertain_matched: int = 0
    checked_rows: list[tuple[int, int]] = field(default_factory=list)  # sheet-row (source_row) runs in range
    matched_rows: list[tuple[int, int]] = field(default_factory=list)  # sheet-row runs of the matched rows
    filter_bases: dict[int, set[str]] = field(default_factory=dict)  # numeric filter column → bases in range
    key_bases: dict[int, set[str]] = field(default_factory=dict)  # key column → bases of the matched rows
    numbers: Numbers = field(default_factory=Numbers)
    units: set[str | None] = field(default_factory=set)
    unconfirmed: int = 0
    unconfirmed_read: bool = False  # a filter read a value whose unit is unconfirmed (rows in range)
    not_calculated: int = 0
    missing: int = 0
    temporal: tuple[str, str] | None = None
    temporal_count: int = 0
    groups: list[tuple[tuple, TypedValue | None, int, Numbers]] = field(default_factory=list)
    buckets: list[tuple[tuple, TypedValue | None, int]] = field(default_factory=list)
    rows: list[DatasetRow] = field(default_factory=list)


def evaluate_rows(compiled: Compiled, rows: Iterable[DatasetRow]) -> Summary:
    """The memory evaluator: the reference meaning of every operation."""
    summary = Summary()
    matched: list[DatasetRow] = []
    compared = {rule.ordinal for rule in compiled.filters if compares_numbers(rule)}
    checked: list[int] = []
    for row in rows:
        if row.row_kind == "total":
            summary.total_rows += 1
            continue
        if row.hidden and not compiled.include_hidden:
            summary.hidden_excluded += 1
            continue
        checked.append(row.source_row)
        summary.unconfirmed_read |= any(basis(row.values.get(rule.ordinal)) == UNCONFIRMED_BASIS
                                        for rule in compiled.filters)
        for ordinal in compared:
            found = basis(row.values.get(ordinal))
            summary.filter_bases.setdefault(ordinal, set()).update(() if found is None else (found,))
        if not all(passes(rule, row.values.get(rule.ordinal)) for rule in compiled.filters):
            summary.filtered += 1
            continue
        matched.append(row)
    summary.matched = len(matched)
    summary.uncertain_matched = sum(row.row_kind == "uncertain_total" for row in matched)
    summary.checked_rows, summary.matched_rows = runs(checked), runs(row.source_row for row in matched)
    for ordinal in key_columns(compiled):
        summary.key_bases[ordinal] = {found for row in matched if (found := basis(row.values.get(ordinal)))
                                      is not None}
    operation = compiled.plan.operation
    groups: dict[tuple, list] = {}
    buckets: dict[tuple, list] = {}
    temporal: list[str] = []
    for row in matched:
        value = row.values.get(compiled.column) if compiled.column is not None else None
        usable = None
        if compiled.column is not None and operation in NUMERIC_OPERATIONS:
            if value is not None and value.formula_value_state == "not_calculated":
                summary.not_calculated += 1
                summary.missing += 1
            elif is_blank(value) or ValueType(value.value_type) not in NUMERIC_TYPES:
                summary.missing += 1
            else:
                summary.unconfirmed += value.unit_state == "unconfirmed"
                summary.units.add(value.unit)
                usable = number(value)
                summary.numbers.add(usable)
        elif operation == "date_range":
            if not is_blank(value) and ValueType(value.value_type) in (ValueType.DATE, ValueType.DATETIME):
                temporal.append(str(value.value))
            else:
                summary.missing += 1
        elif operation == "distribution":
            entry = buckets.setdefault(key_of(value), [value, 0])
            entry[1] += 1
        if compiled.group is not None:
            group_value = row.values.get(compiled.group)
            entry = groups.setdefault(key_of(group_value), [group_value, 0, Numbers()])
            entry[1] += 1
            if usable is not None:
                entry[2].add(usable)
    if temporal:
        summary.temporal, summary.temporal_count = (min(temporal), max(temporal)), len(temporal)
    summary.groups = [(key, sample, count, numbers) for key, (sample, count, numbers) in groups.items()]
    summary.buckets = [(key, sample, count) for key, (sample, count) in buckets.items()]
    if operation == "rows":
        def sort_key(row: DatasetRow):
            return (*(_Ordered(key_of(row.values.get(ordinal)), descending) for ordinal, descending in compiled.sort),
                    row.row_index)
        summary.rows = sorted(matched, key=sort_key)[compiled.start:compiled.start + compiled.limit + 1]
    return summary


class _Ordered:
    """Sort key over typed keys: blanks last, then by type name and value; reversed for descending."""

    def __init__(self, key: tuple, descending: bool):
        self.key, self.descending = key, descending

    def _tuple(self):
        return (self.key[0] == "empty", self.key[0], self.key[1])

    def __lt__(self, other: "_Ordered") -> bool:
        if self._tuple() == other._tuple():
            return False
        if self.key[0] == "empty" or other.key[0] == "empty":
            return other.key[0] == "empty"
        return (self._tuple() > other._tuple()) if self.descending else (self._tuple() < other._tuple())

    def __eq__(self, other) -> bool:
        return self._tuple() == other._tuple()

    def __hash__(self) -> int:
        return hash(self._tuple())


def _decimal_value(value: Decimal | None, unit: ResultUnit) -> TypedValue | None:
    """A numeric aggregate as a typed value. Percent values are stored as ratios with the unit `%` (10 % is 0.1):
    their aggregate is the same kind of ratio and stays `percent` (an average of 0.1 and 0.2 is 15 %), so the
    rule of `TypedValue.amount` reads it as 15 %, never as 0.15 %."""
    if value is None:
        return None
    if unit.unit == "%":
        return TypedValue(raw=None, value=value.normalize(), value_type=ValueType.PERCENT, unit=unit.unit,
                          scale=unit.scale, unit_state=unit.unit_state)
    integral = value == value.to_integral_value()
    return TypedValue(raw=None, value=value.normalize() if not integral else value.quantize(Decimal(1)),
                      value_type=ValueType.INTEGER if integral else ValueType.DECIMAL, unit=unit.unit,
                      scale=unit.scale, unit_state=unit.unit_state)


def _aggregate(operation: str, numbers: Numbers) -> Decimal | None:
    if not numbers.count:
        return None
    if operation == "sum":
        return numbers.total
    if operation == "average":
        return numbers.total / numbers.count
    return numbers.low if operation == "min" else numbers.high


def result_of(compiled: Compiled, summary: Summary, target: ElementRef) -> QueryResult:
    plan, operation = compiled.plan, compiled.plan.operation
    warnings: list[QueryWarning] = []
    if summary.uncertain_matched:
        warnings.append(QueryWarning.AMBIGUOUS_TOTAL_ROWS)
    if summary.not_calculated:
        warnings.append(QueryWarning.FORMULA_NOT_CALCULATED)
    unit = ResultUnit(unit=None, scale=None, unit_state="not_applicable")
    if operation in NUMERIC_OPERATIONS and summary.unconfirmed:
        # Numbers without a stated unit are aggregated as written; the result states no unit (`unconfirmed`).
        # Mixed with numbers of a known unit, or converted to a target unit, they would need the unit they lack.
        if any(found is not None for found in summary.units) or plan.target_unit is not None:
            raise store_error("QUERY_AMBIGUOUS", "numbers without a stated unit cannot be combined with numbers "
                                                 "of a known unit or converted (6.5)")
        unit = ResultUnit(unit=None, scale=None, unit_state="unconfirmed")
    elif operation in NUMERIC_OPERATIONS:
        units = summary.units
        if len(units) > 1:
            raise store_error("UNIT_MISMATCH", "the values have different units")
        found = next(iter(units)) if units else None
        unit = ResultUnit(unit=found, scale=Decimal(1) if found else None,
                          unit_state="confirmed" if found else "not_applicable")
        if plan.target_unit is not None:
            if found != plan.target_unit.unit or (found == "%" and plan.target_unit.scale != 1):
                raise store_error("UNIT_MISMATCH", "the result cannot be converted to the target unit")
            unit = ResultUnit(unit=found, scale=plan.target_unit.scale, unit_state="confirmed")
    elif operation in ("count", "rows", "distribution") and plan.target_unit is not None:
        raise store_error("INVALID_REQUEST", "target_unit applies to numeric aggregates")
    for rule in compiled.filters:
        if compares_numbers(rule):
            operand = basis(rule.value)
            one_basis(summary.filter_bases.get(rule.ordinal, set()) | ({operand} if operand else set()))
    for ordinal in key_columns(compiled):
        one_basis(summary.key_bases.get(ordinal, set()))

    def converted(value: Decimal | None) -> Decimal | None:
        if value is None or plan.target_unit is None:
            return value
        return value / plan.target_unit.scale

    values: dict = {}
    included = summary.matched
    page_size, total_items = compiled.limit, 0
    if operation == "count":
        values["value"] = TypedValue(raw=None, value=Decimal(summary.matched), value_type=ValueType.INTEGER,
                                     unit_state="not_applicable")
    elif operation in NUMERIC_OPERATIONS:
        included = summary.numbers.count
        values["value"] = _decimal_value(converted(_aggregate(operation, summary.numbers)), unit)
    elif operation == "date_range":
        included = summary.temporal_count
        if summary.temporal:
            low, high = summary.temporal
            kind = ValueType.DATETIME if "T" in low or "T" in high else ValueType.DATE
            values["range"] = {"min": TypedValue(raw=low, value=low, value_type=kind),
                               "max": TypedValue(raw=high, value=high, value_type=kind)}
    elif operation == "distribution":
        ordered = sorted(summary.buckets, key=lambda item: (-item[2], str(item[0])))
        total_items = len(ordered)
        page = ordered[compiled.start:compiled.start + page_size]
        values["buckets"] = [Bucket(value=_key_value(key, sample), count=count) for key, sample, count in page]
        values["omitted_count"] = max(0, total_items - compiled.start - len(page))
    if compiled.group is not None:
        ordered_groups = sorted(summary.groups, key=lambda item: (-item[2], str(item[0])))
        total_items = len(ordered_groups)
        page = ordered_groups[compiled.start:compiled.start + page_size]
        groups = []
        for key, sample, count, numbers in page:
            if operation == "count":
                value = TypedValue(raw=None, value=Decimal(count), value_type=ValueType.INTEGER,
                                   unit_state="not_applicable")
            else:
                value = _decimal_value(converted(_aggregate(operation, numbers)), unit) or TypedValue(
                    raw=None, value=None, value_type=ValueType.EMPTY)
            groups.append(Group(key=_key_value(key, sample), value=value, row_count=count))
        values["groups"] = groups
        values["omitted_count"] = max(0, total_items - compiled.start - len(page))
    if operation == "rows":
        values["rows"] = summary.rows[:page_size]
        has_more = len(summary.rows) > page_size
    elif compiled.group is not None or operation == "distribution":
        has_more = compiled.start + page_size < total_items
    else:
        has_more = False
    # 6.5: a result that returns a number without a stated unit (an aggregate of such numbers, or returned rows
    # holding them) warns, so the answer gives no unit; filters and group keys compare them as written.
    if unit.unit_state == "unconfirmed" or any(basis(value) == UNCONFIRMED_BASIS for row in values.get("rows", ())
                                               for value in row.values.values()):
        warnings.append(QueryWarning.UNCONFIRMED_UNIT)
    next_position = compiled.start + page_size
    continuation = Continuation(has_more=has_more,
                                next_cursor=encode_cursor(str(next_position), compiled.binding) if has_more else None)

    origin = table_origin(compiled.dataset.source_location.a1_range)
    positions = {column.ordinal: table_column(column, origin) for column in compiled.dataset.columns}
    every = set(positions)
    filtered = {rule.ordinal for rule in compiled.filters}
    used = ({compiled.column} if compiled.column is not None and operation != "count" else set()) | (
        {compiled.group} if compiled.group is not None else set()) | {ordinal for ordinal, _ in compiled.sort}
    page = runs(row.source_row for row in values.get("rows", ()))

    def cells(sheet_rows: list[tuple[int, int]], ordinals: set[int]) -> list[ElementRef]:
        rows = [(sheet_row_to_table(first, origin), sheet_row_to_table(last, origin)) for first, last in sheet_rows]
        if ordinals == every:
            return [target.model_copy(update={"range": ElementRange(kind="row_range", row_range=RowRange(
                start_row=first, end_row=last))}) for first, last in rows]
        return [target.model_copy(update={"range": ElementRange(kind="cell_range", cell_range=CellRange(
            start_row=first, end_row=last, start_col=low, end_col=high))})
                for low, high in runs(positions[ordinal] for ordinal in ordinals) for first, last in rows]

    if operation == "rows":
        source = cells(page, every)
    elif used:
        source = cells(summary.matched_rows, used)
    else:  # count: what decided the matched rows
        source = cells(summary.matched_rows, filtered or every)
    checked = cells(summary.checked_rows, filtered) + cells(summary.matched_rows, used - filtered)
    if operation == "rows":
        checked += cells(page, every - filtered - used)
    elif not filtered and not used:
        checked = cells(summary.checked_rows, every)

    return QueryResult(
        plan_hash=compiled.plan_hash, matched_count=summary.matched, continuation=continuation,
        included_count=included,
        excluded_counts={"total_row": summary.total_rows, "hidden_row": summary.hidden_excluded,
                         "filter": summary.filtered},
        missing_count=summary.missing, unit=unit, source_ranges=source, checked_ranges=checked,
        warnings=list(dict.fromkeys(warnings)),
        **values)



def dataset_of(element, plan: QueryPlan) -> str:
    """The dataset behind the query target (a dataset-represented table or a dataset element)."""
    if element is None or element.element_type != plan.target.element_type:
        raise store_error("DOCUMENT_NOT_FOUND", "the query target does not exist")
    data = element.extension.data if element.extension else {}
    if element.element_type not in ("table", "dataset") or not data.get("dataset_id") or (
            element.element_type == "table" and data.get("representation") != "dataset"):
        raise store_error("CAPABILITY_UNAVAILABLE", "structured queries run on dataset tables only")
    return data["dataset_id"]


def check_visible(snapshot, visible_generation: int | None, plan: QueryPlan, now) -> None:
    """The snapshot exists, is not past retention and shows the target's generation (4.4)."""
    if snapshot is None:
        raise store_error("RESOURCE_NOT_FOUND", "the snapshot does not exist")
    if snapshot.expires_at is not None and snapshot.expires_at <= now:
        raise store_error("SNAPSHOT_EXPIRED", "the snapshot's retention has ended")
    if visible_generation != plan.target.generation:
        raise store_error("DOCUMENT_NOT_FOUND", "the target is not visible in the snapshot")
