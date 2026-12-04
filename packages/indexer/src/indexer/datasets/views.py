"""The views a query reads (design §7.2). For an alias `t`:

- `t`: the data rows and the rows that may be totals (`_kind` data/uncertain_total; cross tables also leave out
  verified total columns), hidden rows included and marked by `_hidden`. Numbers of a confirmed unit are in its
  base unit (the stored value × the unit's scale: 천원 columns read in 원). `_row` is the source grid row (0-based),
  so `ORDER BY _row` keeps the table's order and lineage can name the rows behind a result.
- `t__all`: every row of the records layer with its `_kind` (data, total, uncertain_total).
- `t__cells`: the source cells (`_row`, `col`, `text`, `value_type`, `num` — in the base unit of `unit`, like
  the table view —, `dt`, `unit`, `header`, `hidden`, `note` — a footnote mark of a value such as `*` or
  `주1)` —, `norm`).

Views are trusted SQL over the internal tables `_s<n>_r` and `_s<n>_c`; model SQL can only name the views.
"""
from dataclasses import dataclass

from indexer.contract.datasets import DatasetColumnInfo, TableDataset
from indexer.tables.layers import LONG_COLUMN_NAMES, distinct_names


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class ViewColumn:
    name: str                      # the name SQL uses
    info: DatasetColumnInfo | None  # None for system columns
    unit: str | None = None        # the unit numbers have in the view (base unit after scaling)
    unit_state: str | None = None


@dataclass(frozen=True)
class TableViews:
    alias: str
    dataset: TableDataset
    records: str | None            # internal table names
    cells: str
    views: tuple[tuple[str, str], ...]
    columns: dict[str, ViewColumn]  # columns of the main view `alias` (and `alias__all`) by name

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.views]


def _display_names(columns: list[DatasetColumnInfo], reserved: tuple[str, ...] = ()) -> list[str]:
    return distinct_names([column.name for column in columns], reserved)


def _scaled(column: DatasetColumnInfo) -> str:
    physical = quote(column.physical_name)
    if column.sql_type.startswith("DECIMAL") and column.unit_state == "confirmed" and column.scale \
            and column.scale != 1:
        return f"({physical} * {column.scale:f})"
    return physical


def table_views(alias: str, dataset: TableDataset, index: int) -> TableViews:
    records = f"_s{index}_r" if any(file.layer == "records" for file in dataset.files) else None
    cells = f"_s{index}_c"
    views: list[tuple[str, str]] = []
    columns: dict[str, ViewColumn] = {}
    if records is not None and dataset.layout == "long":
        by_role: dict[str, list[DatasetColumnInfo]] = {}
        for column in dataset.columns:
            by_role.setdefault(column.role, []).append(column)
        heads = by_role.get("row_header", []) + by_role.get("header_level", [])
        value = by_role["value"][0]
        unit, scale, state, kind = (by_role[role][0] for role in ("unit", "unit_scale", "unit_state", "col_kind"))
        # the names the view adds below are kept for those columns (a row header named `단위` gives way)
        value_name, unit_name, _, state_name, kind_name = LONG_COLUMN_NAMES
        names = _display_names(heads, LONG_COLUMN_NAMES)
        parts = [f"{quote(column.physical_name)} AS {quote(name)}" for column, name in zip(heads, names, strict=True)]
        columns |= {name: ViewColumn(name, column) for column, name in zip(heads, names, strict=True)}
        if value.sql_type.startswith("DECIMAL"):
            expression = (f"CASE WHEN {quote(state.physical_name)} = 'confirmed' AND {quote(scale.physical_name)} "
                          f"IS NOT NULL THEN {quote(value.physical_name)} * {quote(scale.physical_name)} "
                          f"ELSE {quote(value.physical_name)} END")
        else:
            expression = quote(value.physical_name)
        parts += [f"{expression} AS {quote(value_name)}", f"{quote(unit.physical_name)} AS {quote(unit_name)}",
                  f"{quote(state.physical_name)} AS {quote(state_name)}",
                  f"{quote(kind.physical_name)} AS {quote(kind_name)}"]
        columns |= {value_name: ViewColumn(value_name, value), unit_name: ViewColumn(unit_name, unit),
                    state_name: ViewColumn(state_name, state), kind_name: ViewColumn(kind_name, kind)}
        body = ", ".join(parts)
        views.append((alias, (f"SELECT _src_r AS _row, _hidden, {body} FROM {records} "
                             f"WHERE _kind IN ('data', 'uncertain_total') AND {quote(kind.physical_name)} <> 'total'")))
        views.append((f"{alias}__all", f"SELECT _src_r AS _row, _hidden, _kind, {body} FROM {records}"))
    elif records is not None:
        names = _display_names(dataset.columns)
        parts = [f"{_scaled(column)} AS {quote(name)}" for column, name in zip(dataset.columns, names, strict=True)]
        for column, name in zip(dataset.columns, names, strict=True):
            columns[name] = ViewColumn(name, column, column.unit, column.unit_state)
        body = ", ".join(parts)
        views.append((alias, (f"SELECT _src_rows[1] AS _row, _hidden, {body} FROM {records} "
                             "WHERE _kind IN ('data', 'uncertain_total')")))
        views.append((f"{alias}__all", f"SELECT _src_rows[1] AS _row, _hidden, _kind, {body} FROM {records}"))
    views.append((f"{alias}__cells", (f"SELECT r AS _row, c AS col, text, value_type, "
                                      f"CASE WHEN scale IS NOT NULL THEN num * scale ELSE num END AS num, dt, unit, "
                                      f"header, hidden, note, norm "
                                     f"FROM {cells}")))
    return TableViews(alias, dataset, records, cells, tuple(views), columns)
