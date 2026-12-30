"""Contract 6.5 structured queries over table datasets (design table-datasets §7): the `query` tool takes SQL a
model wrote over named tables and returns a typed result with its lineage.

Input `TableQuery`: the tables (each an element reference under an alias), one SELECT over the aliases' views and
the interpretation the SQL implements (assumptions included). Every alias `t` gives three views: `t` (data rows and
rows that may be totals, numbers in their base unit, `_row` is the source grid row, `_hidden` marks hidden rows),
`t__all` (every row with its `_kind`) and `t__cells` (the source cells).

Result `TableQueryResult`: columns, at most `limit` rows, the total row count, whether it is exhaustive, the
lineage (source grid rows behind each result row, or the whole tables) and warnings (`UNCONFIRMING_WARNINGS` keep
it from being a confirmed result).
"""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from indexer.contract.base import ContractModel
from indexer.contract.values import ElementRef, RequestInput, RowRange, TypedValue, ValueType

ALIAS_PATTERN = r"^[a-z][a-z0-9_]{0,30}$"
MAX_TABLES = 4
MAX_SQL_CHARS = 20_000
MAX_ROWS = 100

# Warnings after which a successful query is still not a confirmed complete result (6.5, 7.3, 7.6).
FILTER_VALUE_NOT_FOUND = "filter_value_not_found"
EMPTY_RESULT_UNVERIFIED = "empty_result_unverified"
UNPROCESSED_CELLS_USED = "unprocessed_cells_used"
TRUNCATED = "truncated"
MIXED_UNITS = "mixed_units"
AMBIGUOUS_TOTAL_ROWS = "ambiguous_total_rows"
VALUES_EXCLUDED = "values_excluded"
UNCONFIRMING_WARNINGS = frozenset({FILTER_VALUE_NOT_FOUND, EMPTY_RESULT_UNVERIFIED, UNPROCESSED_CELLS_USED, TRUNCATED,
                                   MIXED_UNITS, AMBIGUOUS_TOTAL_ROWS, VALUES_EXCLUDED})
# Warnings shown with the result that do not keep it from being confirmed (design §9.4).
UNCONFIRMED_UNIT = "unconfirmed_unit"
STRUCTURE_INFERRED = "structure_inferred"
FORMULA_CACHED = "formula_cached"
APPROXIMATE = "approximate"
INFO_WARNINGS = frozenset({UNCONFIRMED_UNIT, STRUCTURE_INFERRED, FORMULA_CACHED, APPROXIMATE})


class QueryTable(ContractModel):
    alias: Annotated[str, Field(pattern=ALIAS_PATTERN)]
    target: ElementRef


class TableQuery(RequestInput):
    tables: Annotated[list[QueryTable], Field(min_length=1, max_length=MAX_TABLES)]
    sql: Annotated[str, Field(min_length=1, max_length=MAX_SQL_CHARS)]
    interpretation: Annotated[str, Field(min_length=1, max_length=2000)]

    @model_validator(mode="after")
    def _distinct_views(self):
        """Every alias names its own three views: aliases differ and none is another alias's `__all`/`__cells`."""
        aliases = [table.alias for table in self.tables]
        if len(set(aliases)) != len(aliases):
            raise ValueError("table aliases must be distinct")
        views = {f"{alias}{suffix}" for alias in aliases for suffix in ("__all", "__cells")}
        if clash := sorted(set(aliases) & views):
            raise ValueError(f"an alias may not be another alias's view name: {', '.join(clash)}")
        return self


class TableUse(ContractModel):
    alias: str
    target: ElementRef
    dataset_id: str
    content_hash: str
    columns: list[str]                  # columns of the table the SQL names


class ResultColumn(ContractModel):
    name: str
    sql_type: str
    value_type: ValueType
    approximate: bool = False           # a floating point result (an average, a division)
    unit: str | None = None             # base unit, when the column is a column of one table or an aggregate of it
    unit_state: Literal["confirmed", "unconfirmed", "not_applicable"] | None = None
    source: str | None = None           # `alias.column` it comes from, when it is that column or an aggregate of it


class RowLineage(ContractModel):
    alias: str
    ranges: list[RowRange]              # source grid rows (0-based, header rows included in the numbering)
    row_count: Annotated[int, Field(ge=0)]
    complete: bool                      # False when the ranges were cut (too many rows or ranges)


class Lineage(ContractModel):
    level: Literal["row", "group", "table"]
    rows: list[list[RowLineage]] | None = None   # aligned with the result rows (row and group levels)


class RowHeaderValues(ContractModel):
    """The values one row-header column (a label, a unit column, a cross table's column heads) has on the rows a
    result read; given when a number of the result has no confirmed unit, for the model to judge (design §9.4)."""
    column: str
    values: list[str]
    complete: bool                      # False when rows, combinations or values were cut


class ContextText(ContractModel):
    """A text found with a table without a search: linked to it by a structural relation (`relation`: `caption_of`,
    `footnote_of`), or reference context whose relation to the table is not established (`position`: just before or
    after it among its siblings, or a footnote of its source unit, `same_unit`)."""
    text: str
    relation: str | None = None
    position: Literal["before", "after", "same_unit"] | None = None


class ColumnHeaders(ContractModel):
    """The header texts of a column the SQL names, from the top: an upper header may state a unit or a condition
    of the column (`매출액(억원) > 2022`) that is not confirmed as its own."""
    column: str
    header_path: list[str]


class TableContext(ContractModel):
    """What a table states around its cells, kept as written for the model to judge units and conditions from: its
    caption, the upper headers of the columns read, linked elements and nearby text, and the footnote marks of its
    values (design §9.4)."""
    alias: str
    caption: str | None = None
    headers: list[ColumnHeaders] = Field(default_factory=list)
    linked: list[ContextText] = Field(default_factory=list)
    nearby: list[ContextText] = Field(default_factory=list)
    cell_notes: list[str] = Field(default_factory=list)   # footnote marks (`*`, `주1)`) of its values
    # `values_read`: on the values of the rows and columns the result read; `table`: somewhere in the table (a
    # result whose lineage names no rows), not established on the values read
    cell_notes_scope: Literal["values_read", "table"] = "values_read"
    cell_notes_complete: bool = True                     # False when rows or marks were cut


class TableQueryResult(ContractModel):
    query_hash: str
    sql: str
    interpretation: str
    tables: list[TableUse]
    columns: list[ResultColumn]
    rows: list[list[TypedValue]]
    row_count: Annotated[int, Field(ge=0)]
    truncated: bool
    exhaustive: bool
    lineage: Lineage
    warnings: list[str]
    unmatched_values: list[dict] | None = None   # literals of an empty result that no row of their column holds
    row_headers: list[RowHeaderValues] | None = None  # row-header values of the rows read (numbers of no unit)
    table_context: list[TableContext] | None = None  # caption, text around and notes of the tables read
    # Element ranges the result depends on (lineage rows, or whole tables) and the tables it read (1.2).
    source_ranges: list[ElementRef]
    checked_ranges: list[ElementRef]

    @property
    def unitless(self) -> bool:
        """A number of the result has no confirmed unit: the model judges it from the context the result keeps."""
        return any(column.unit_state == "unconfirmed" and column.value_type in (ValueType.INTEGER, ValueType.DECIMAL)
                   for column in self.columns)
