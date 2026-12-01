"""Contract 6.5 structured query plans and results (the `query` tool's input and output; `DatasetStore.execute`
runs them on the storage side, 4.5)."""
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, model_validator

from indexer.contract.base import ContractModel
from indexer.contract.model import DatasetRow
from indexer.contract.values import Continuation, ElementRef, TypedValue

Side = Literal["left", "right"]
MAX_OFFSET = 5000
MAX_LIMIT = 100
MAX_FILTERS = 20
NUMERIC_OPERATIONS = frozenset({"sum", "average", "min", "max"})


class ColumnRef(ContractModel):
    side: Side | None = None
    column_index: Annotated[int, Field(ge=0)] | None = None
    source_column: Annotated[str, Field(pattern=r"^[A-Z]{1,3}$")] | None = None
    axis_path: Annotated[list[str], Field(min_length=1)] | None = None
    column_name: Annotated[str, Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def _names_a_column(self):
        if (self.column_index is None and self.source_column is None and self.axis_path is None
                and self.column_name is None):
            raise ValueError("a column reference sets at least one column field")
        return self


class FilterOperator(StrEnum):
    EQ = "eq"
    NE = "ne"
    LT = "lt"
    LTE = "lte"
    GT = "gt"
    GTE = "gte"
    CONTAINS = "contains"
    IS_BLANK = "is_blank"
    NOT_BLANK = "not_blank"


class TableFilter(ContractModel):
    column: ColumnRef
    operator: FilterOperator
    value: TypedValue | None = None
    blanks: Literal["include", "exclude"]

    @model_validator(mode="after")
    def _value_for_operator(self):
        if (self.operator in (FilterOperator.IS_BLANK, FilterOperator.NOT_BLANK)) != (self.value is None):
            raise ValueError("is_blank/not_blank take no value; the other operators need one")
        return self


class TargetUnit(ContractModel):
    unit: str
    scale: Annotated[Decimal, Field(gt=0)]


class SortKey(ContractModel):
    column: ColumnRef
    direction: Literal["asc", "desc"]


class RowPair(ContractModel):
    left_row: Annotated[int, Field(ge=1)]
    right_row: Annotated[int, Field(ge=1)]


class ApprovedJoin(ContractModel):
    target: ElementRef
    approved_pairs: Annotated[list[RowPair], Field(min_length=1, max_length=5000)]


class JoinKey(ContractModel):
    left: ColumnRef
    right: ColumnRef
    type: Literal["text", "number", "date", "datetime", "boolean"]


class MappedJoin(ContractModel):
    target: ElementRef
    cardinality: Literal["one_to_one", "one_to_many", "many_to_one"]
    keys: Annotated[list[JoinKey], Field(min_length=1, max_length=4)]


class QueryPlan(ContractModel):
    target: ElementRef
    operation: Literal["count", "distribution", "date_range", "rows", "sum", "average", "min", "max"]
    column: ColumnRef | None = None
    group_by: ColumnRef | None = None
    filters: Annotated[list[TableFilter], Field(max_length=MAX_FILTERS)] | None = None
    include_hidden_rows: bool | None = None
    aggregate_unit: Literal["auto", "pairs", "left_rows", "right_rows"] | None = None
    target_unit: TargetUnit | None = None
    sort: list[SortKey] | None = None
    offset: Annotated[int, Field(ge=0, le=MAX_OFFSET)] | None = None
    cursor: str | None = None
    limit: Annotated[int, Field(ge=1, le=MAX_LIMIT)] | None = None
    join: Annotated[ApprovedJoin | MappedJoin, Field(union_mode="left_to_right")] | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.operation not in ("count", "rows") and self.column is None:
            raise ValueError(f"{self.operation} needs a column (6.5)")
        if self.group_by is not None and self.operation not in NUMERIC_OPERATIONS | {"count"}:
            raise ValueError("group_by applies to count and numeric aggregates (6.5)")
        if self.cursor is not None and self.offset:
            raise ValueError("a cursor continues the issuing plan; offset cannot change with it (6.5)")
        return self


class QueryWarning(StrEnum):
    MIXED_UNITS = "mixed_units"
    UNCONFIRMED_UNIT = "unconfirmed_unit"
    FORMULA_NOT_CALCULATED = "formula_not_calculated"
    DEGRADED_CELLS_USED = "degraded_cells_used"
    AMBIGUOUS_TOTAL_ROWS = "ambiguous_total_rows"
    DUPLICATED_JOIN_VALUES = "duplicated_join_values"


class ValueRange(ContractModel):
    min: TypedValue
    max: TypedValue


class Bucket(ContractModel):
    value: TypedValue
    count: Annotated[int, Field(ge=0)]


class Group(ContractModel):
    key: TypedValue
    value: TypedValue
    row_count: Annotated[int, Field(ge=0)]


class JoinedRows(ContractModel):
    left: DatasetRow
    right: DatasetRow


class PairBased(ContractModel):
    value: TypedValue | None = None
    buckets: list[Bucket] | None = None


class ResultUnit(ContractModel):
    unit: str | None
    scale: Decimal | None
    unit_state: Literal["confirmed", "unconfirmed", "not_applicable"] | None


ExcludedReason = Literal["total_row", "hidden_row", "filter"]


class QueryResult(ContractModel):
    plan_hash: str
    matched_count: Annotated[int, Field(ge=0)]
    value: TypedValue | None = None
    range: ValueRange | None = None
    buckets: list[Bucket] | None = None
    groups: list[Group] | None = None
    omitted_count: Annotated[int, Field(ge=0)] | None = None
    continuation: Continuation
    rows: list[Annotated[DatasetRow | JoinedRows, Field(union_mode="left_to_right")]] | None = None
    aggregate_unit: Literal["pairs", "left_rows", "right_rows"] | None = None
    pair_based: PairBased | None = None
    included_count: Annotated[int, Field(ge=0)]
    excluded_counts: dict[ExcludedReason, Annotated[int, Field(ge=0)]]
    missing_count: Annotated[int, Field(ge=0)]
    unit: ResultUnit
    source_ranges: list[ElementRef]
    # Beyond the 6.5 table: the cells the conditions and the operation read (`CheckedRange` as an `ElementRef`
    # with a `CellRange`, or a `row_range` for whole rows, 1.2), rows checked without a match included;
    # `source_ranges` keeps the cells the result depends on. The pre-provision check (plan P-17) assesses exactly
    # this input range: an empty match still read its filter columns, unrelated columns are not named.
    checked_ranges: list[ElementRef]
    warnings: list[QueryWarning | str]
