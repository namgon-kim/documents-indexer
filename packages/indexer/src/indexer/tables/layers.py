"""The two dataset layers of a table (design §6.1, §6.2).

`cells`: one row per source cell, lossless (text, raw, parsed value, unit, header and hidden marks, quality, source
location). `records`: the interpreted rows SQL reads — one row per data row (`records`, `key_value`), or one row
per data cell in long format (`cross_tab`). Column types come from a profiling pass over every value first
(`Profiler`), so a streamed sheet is read twice: once to profile, once to write.

Stored numbers are exact decimals as written; a unit's scale (천원 = 1000) is column metadata, applied by the query
view (design §7.2). A percent is a ratio (contract 1.6).
"""
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Literal

from indexer.tables.grid import GridCell, TableGrid
from indexer.tables.structure import Column, TableStructure, Unit, parsed
from indexer.tables.values import EMPTY, Parsed

LAYERS_RULES_VERSION = "tables-layers-2"
_NOT_WORD = re.compile(r"[\W_]+")
MAX_PLACES = 18
MAX_INTEGER_DIGITS = 20
CELL_NUM_PLACES = 12
TYPE_SHARE = Decimal("0.95")
TOP_VALUES = 20
ALL_VALUES = 200  # a column with at most this many distinct values keeps them all (its values become searchable)
_DISTINCT_CAP = 100_000

Role = Literal["system", "row_header", "attribute", "measure", "key", "value", "header_level", "unit",
               "unit_scale", "unit_state", "col_kind", "source"]


@dataclass(frozen=True)
class ColumnSpec:
    physical: str
    name: str
    sql_type: str                     # DECIMAL(38,s) / VARCHAR / DATE / TIMESTAMP / TIME / BOOLEAN / BIGINT / ...
    role: Role
    value_type: str = "text"          # contract ValueType value
    places: int = 0
    path: tuple[str, ...] = ()
    src_cols: tuple[int, ...] = ()
    kind: Literal["data", "total", "uncertain_total"] = "data"
    unit: str | None = None
    unit_scale: Decimal | None = None
    unit_state: Literal["confirmed", "unconfirmed", "not_applicable"] = "not_applicable"
    unit_scope: str | None = None
    mixed_units: bool = False
    null_count: int = 0
    unparsed_count: int = 0
    distinct_count: int = 0
    min_value: str | None = None
    max_value: str | None = None
    top_values: tuple[str, ...] = ()
    overflow: bool = False


@dataclass
class _Stats:
    kinds: Counter = field(default_factory=Counter)
    places: Counter = field(default_factory=Counter)   # most digits after the point, by kind
    digits: int = 0
    units: Counter = field(default_factory=Counter)
    nulls: int = 0
    distinct: set = field(default_factory=set)
    top: Counter = field(default_factory=Counter)
    clock_times: bool = False   # a datetime with a time of day (not only midnights)

    def add(self, value: Parsed, text: str) -> None:
        if value.kind == "empty":
            self.nulls += 1
            return
        self.kinds[value.kind] += 1
        if value.kind == "datetime" and isinstance(value.value, datetime) and value.value.time() != time():
            self.clock_times = True
        if value.is_number and isinstance(value.value, Decimal):
            self.places[value.kind] = max(self.places[value.kind], value.places)
            whole = abs(value.value).to_integral_value(rounding="ROUND_DOWN")
            self.digits = max(self.digits, len(str(whole)) if whole else 1)
            self.units[(value.unit, value.scale)] += 1
        key = text.strip()
        if len(self.distinct) < _DISTINCT_CAP:
            self.distinct.add(key)
        if len(self.top) < 10 * TOP_VALUES or key in self.top:  # every value while there are at most 200
            self.top[key] += 1


def _decide(stats: _Stats, unit: Unit | None) -> tuple[str, str, int, bool]:
    """(sql_type, value_type, places, overflow) of a column from its values (design §5)."""
    total = sum(stats.kinds.values())
    if not total:
        return "VARCHAR", "empty", 0, False

    def share(*kinds: str) -> Decimal:
        return Decimal(sum(stats.kinds[kind] for kind in kinds)) / total

    percent_header = unit is not None and unit.unit == "%"
    if share("number", "percent") >= TYPE_SHARE:
        percent = stats.kinds["percent"] >= stats.kinds["number"] or percent_header
        if percent_header:
            places = max(stats.places["percent"], stats.places["number"] + 2 if stats.kinds["number"] else 0)
        else:
            places = stats.places["percent" if percent else "number"]
        if places > MAX_PLACES or stats.digits > MAX_INTEGER_DIGITS:
            return "VARCHAR", "text", 0, True
        value_type = "percent" if percent else ("integer" if places == 0 else "decimal")
        return f"DECIMAL(38,{places})", value_type, places, False
    if share("date") >= TYPE_SHARE or (share("date", "datetime") >= TYPE_SHARE and not stats.clock_times):
        return "DATE", "date", 0, False
    if share("date", "datetime") >= TYPE_SHARE:
        return "TIMESTAMP", "datetime", 0, False
    if share("time") >= TYPE_SHARE:
        return "TIME", "time", 0, False
    if share("boolean") >= TYPE_SHARE:
        return "BOOLEAN", "boolean", 0, False
    return "VARCHAR", "text", 0, False


class Profiler:
    """Collects the values of each content column, then decides its type, unit and statistics."""

    def __init__(self, count: int):
        self.stats = [_Stats() for _ in range(count)]

    def add(self, row: Sequence[tuple[Parsed, str]]) -> None:
        for stats, (value, text) in zip(self.stats, row, strict=True):
            stats.add(value, text)

    def finish(self, drafts: Sequence[ColumnSpec], units: Sequence[Unit | None]) -> list[ColumnSpec]:
        specs = []
        for draft, stats, unit in zip(drafts, self.stats, units, strict=True):
            sql_type, value_type, places, overflow = _decide(stats, unit)
            numeric = sql_type.startswith("DECIMAL")
            wanted = "percent" if value_type == "percent" else "number"
            unparsed = sum(count for kind, count in stats.kinds.items()
                           if (numeric and kind not in ("number", "percent"))
                           or (numeric and kind in ("number", "percent") and _kind_mismatch(kind, wanted, unit))
                           or (not numeric and sql_type != "VARCHAR" and kind != value_type
                               and not (sql_type in ("TIMESTAMP", "DATE") and kind in ("date", "datetime"))))
            cell_units = {key for key in stats.units if key[0] is not None}
            resolved, scope, mixed = unit, unit.scope if unit else None, False
            if numeric and value_type != "percent" and cell_units:
                if len(cell_units) == 1 and (unit is None or (unit.unit, unit.scale) == next(iter(cell_units))):
                    found = next(iter(cell_units))
                    resolved = Unit(found[0], found[1] or Decimal(1), "cell")
                    scope = "cell"
                else:
                    mixed = True
            if value_type == "percent":
                unit_fields: dict[str, Any] = {"unit": "%", "unit_scale": None, "unit_state": "confirmed",
                                               "unit_scope": scope or "cell"}
            elif numeric:
                unit_fields = {"unit": resolved.unit if resolved and not mixed else None,
                               "unit_scale": resolved.scale if resolved and not mixed and resolved.scale != 1
                               else None,
                               "unit_state": "confirmed" if resolved and not mixed else "unconfirmed",
                               "unit_scope": scope if resolved and not mixed else None}
            else:
                unit_fields = {"unit": None, "unit_scale": None, "unit_state": "not_applicable", "unit_scope": None}
            every = len(stats.distinct) <= ALL_VALUES and sql_type == "VARCHAR"
            top = tuple(text for text, _ in stats.top.most_common(ALL_VALUES if every else TOP_VALUES) if text)
            specs.append(replace(draft, sql_type=sql_type, value_type=value_type, places=places,
                                 overflow=overflow, mixed_units=mixed, null_count=stats.nulls,
                                 unparsed_count=unparsed, distinct_count=len(stats.distinct),
                                 top_values=top, **unit_fields))
        return specs


def _kind_mismatch(kind: str, wanted: str, unit: Unit | None) -> bool:
    if unit is not None and unit.unit == "%":
        return False  # numbers under a % header are percents
    return kind != wanted


def convert(spec: ColumnSpec, value: Parsed, text: str) -> Any:
    """The stored value of one cell in a column; None for an empty value or one the type cannot hold."""
    if value.kind == "empty":
        return None
    if spec.sql_type == "VARCHAR":
        return text.strip() if text.strip() else (str(value.value) if value.value is not None else None)
    if spec.sql_type.startswith("DECIMAL"):
        if not value.is_number or not isinstance(value.value, Decimal):
            return None
        number = value.value
        if spec.value_type == "percent" and value.kind == "number":
            if spec.unit_scope in ("column_header", "caption", "note") or spec.unit == "%":
                number = number / 100
            else:
                return None
        elif spec.value_type != "percent" and value.kind == "percent":
            return None
        return number.quantize(Decimal(1).scaleb(-spec.places))
    if spec.sql_type == "DATE":
        if value.kind == "datetime" and isinstance(value.value, datetime):
            return value.value.date()
        return value.value if value.kind == "date" else None
    if spec.sql_type == "TIMESTAMP":
        if value.kind == "datetime":
            return value.value
        return datetime.combine(value.value, time()) if value.kind == "date" else None
    if spec.sql_type == "TIME":
        return value.value if value.kind == "time" else None
    if spec.sql_type == "BOOLEAN":
        return value.value if value.kind == "boolean" else None
    return None


# --- layouts -------------------------------------------------------------------------------------------------

SYSTEM_RECORD_COLUMNS = (
    ColumnSpec("_row", "_row", "BIGINT", "system"),
    ColumnSpec("_src_rows", "_src_rows", "INTEGER[]", "system"),
    ColumnSpec("_kind", "_kind", "VARCHAR", "system"),
    ColumnSpec("_hidden", "_hidden", "BOOLEAN", "system"),
    ColumnSpec("_quality", "_quality", "VARCHAR", "system"),
)
LONG_SYSTEM_COLUMNS = (
    ColumnSpec("_src_r", "_src_r", "INTEGER", "system"),
    ColumnSpec("_src_c", "_src_c", "INTEGER", "system"),
)

CELL_COLUMNS = (
    ("r", "INTEGER"), ("c", "INTEGER"), ("row_span", "INTEGER"), ("col_span", "INTEGER"), ("text", "VARCHAR"),
    ("raw", "VARCHAR"), ("value_type", "VARCHAR"), ("num", f"DECIMAL(38,{CELL_NUM_PLACES})"), ("dt", "TIMESTAMP"),
    ("flag", "BOOLEAN"), ("unit", "VARCHAR"), ("scale", "DECIMAL(38,0)"), ("unit_state", "VARCHAR"),
    ("formula_state", "VARCHAR"), ("header", "BOOLEAN"), ("hidden", "BOOLEAN"), ("quality", "VARCHAR"),
    ("src", "VARCHAR"), ("note", "VARCHAR"), ("fragment", "INTEGER"), ("norm", "VARCHAR"),
)


# the columns the long layout adds after the row headers and header levels (their names in the query view)
LONG_COLUMN_NAMES = ("값", "단위", "단위 배율", "단위 상태", "열 구분")
SYSTEM_NAMES = frozenset({"_row", "_hidden", "_kind"})  # system columns of the query views


def distinct_names(names: Sequence[str], reserved: Iterable[str] = ()) -> list[str]:
    """`names` made distinct (case folded) from each other, from the system names and from `reserved`: a later or
    colliding name gets ` #2`, ` #3`, …"""
    seen = {name.casefold() for name in (*SYSTEM_NAMES, *reserved)}
    result = []
    for name in names:
        candidate, index = name, 2
        while candidate.casefold() in seen:
            candidate, index = f"{name} #{index}", index + 1
        seen.add(candidate.casefold())
        result.append(candidate)
    return result


def search_key(text: str) -> str:
    """The cells layer's `norm`: NFKC, case folded, letters and digits only. Any exact-match normalization removes
    at most this much, so `contains(norm, search_key(value))` finds every cell an exact match can match."""
    return _NOT_WORD.sub("", unicodedata.normalize("NFKC", text or "").casefold())


@dataclass(frozen=True)
class TableLayers:
    structure: TableStructure
    layout: Literal["records", "long", "key_value", "none"]
    columns: tuple[ColumnSpec, ...]          # records layer: system columns first, then content columns
    records: tuple[tuple, ...]               # aligned with `columns`
    cells: tuple[tuple, ...]                 # aligned with `CELL_COLUMNS`
    rules_version: str = LAYERS_RULES_VERSION

    @property
    def content_columns(self) -> list[ColumnSpec]:
        return [column for column in self.columns if column.role != "system"]


def build_layers(grid: TableGrid, structure: TableStructure) -> TableLayers:
    anchors = grid.anchors()
    cells = tuple(cell_rows(grid, structure, anchors))
    if structure.state == "unresolved":
        return TableLayers(structure, "none", (), (), cells)
    if structure.shape == "cross_tab":
        columns, records = _long(grid, structure, anchors)
        return TableLayers(structure, "long", columns, records, cells)
    if structure.shape == "key_value":
        columns, records = _wide(grid, structure, anchors, key_value=True)
        return TableLayers(structure, "key_value", columns, records, cells)
    columns, records = _wide(grid, structure, anchors, key_value=False)
    return TableLayers(structure, "records", columns, records, cells)


def _value_at(anchors, structure: TableStructure, row: int, col: int) -> tuple[Parsed, str, GridCell | None]:
    """The value a record sees at (row, col): a merged cell fills the rows it spans downwards (a label spanning
    data rows applies to each), but not the columns to its right."""
    cell = anchors[row][col]
    if cell is None or cell.col != col:
        return EMPTY, "", None
    if cell.row != row and structure.row_kinds[cell.row] not in ("data", "total", "uncertain_total"):
        return EMPTY, "", None
    return parsed(cell), cell.text, cell


def _used_columns(grid: TableGrid, structure: TableStructure, anchors) -> list[Column]:
    data = structure.data_rows
    return [column for column in structure.columns
            if column.path or any(_value_at(anchors, structure, r, column.col)[0].kind != "empty" for r in data)]


def _row_flags(grid: TableGrid, structure: TableStructure, anchors, row: int) -> tuple[bool, str]:
    cells = [cell for cell in anchors[row] if cell is not None]
    hidden = row in grid.signals.hidden_rows or any(cell.hidden and cell.row == row for cell in cells)
    quality = "degraded" if any(cell.quality == "degraded" for cell in cells) else "accepted"
    return hidden, quality


def _column_unit(structure: TableStructure, column: Column) -> Unit | None:
    """Contract 1.6 for a records column: its header's unit, else the unit every data row states in its row header
    (one shared unit; rows of different units leave it unconfirmed), else the caption's."""
    return column.unit or _shared_row_unit(structure) or structure.caption_unit


def _shared_row_unit(structure: TableStructure) -> Unit | None:
    data = [row for row, kind in enumerate(structure.row_kinds) if kind == "data"]
    units = {structure.row_units.get(row) for row in data}
    return next(iter(units)) if data and len(units) == 1 else None


def _wide(grid, structure, anchors, *, key_value: bool) -> tuple[tuple[ColumnSpec, ...], tuple[tuple, ...]]:
    used = _used_columns(grid, structure, anchors)
    names = ["항목", "값"] if key_value else [column.name for column in used]
    drafts = [ColumnSpec(f"c{index}", names[index] if index < len(names) else column.name, "VARCHAR",
                         _role(column, key_value, index), path=column.path, src_cols=(column.col,), kind=column.kind)
              for index, column in enumerate(used)]
    units = [None if key_value else _column_unit(structure, column) for column in used]
    rows = structure.data_rows
    profiler = Profiler(len(used))
    for r in rows:
        profiler.add([_value_at(anchors, structure, r, column.col)[:2] for column in used])
    specs = profiler.finish(drafts, units)
    if key_value:
        specs[0] = replace(specs[0], sql_type="VARCHAR", value_type="text", unparsed_count=0)
    records = []
    for index, r in enumerate(rows):
        hidden, quality = _row_flags(grid, structure, anchors, r)
        values = []
        for spec, column in zip(specs, used, strict=True):
            value, text, _ = _value_at(anchors, structure, r, column.col)
            values.append(convert(spec, value, text))
        records.append((index, [r], structure.row_kinds[r], hidden, quality, *values))
    return (*SYSTEM_RECORD_COLUMNS, *specs), tuple(records)


def _role(column: Column, key_value: bool, index: int) -> Role:
    if key_value:
        return "key" if index == 0 else "value"
    return "row_header" if column.row_header else "attribute"


def _long(grid, structure, anchors) -> tuple[tuple[ColumnSpec, ...], tuple[tuple, ...]]:
    used = _used_columns(grid, structure, anchors)
    heads = [column for column in used if column.row_header]
    measures = [column for column in used if not column.row_header]
    levels = max((len(column.path) for column in measures), default=0) or 1
    level_names = ["열 머리"] if levels == 1 else [f"열 머리 {level + 1}" for level in range(levels)]
    # a row header may be named like a column the long layout adds (`구분 | 단위 | 2022 | …`): it gives way
    head_names = distinct_names([column.name for column in heads], reserved=(*level_names, *LONG_COLUMN_NAMES))
    head_drafts = [ColumnSpec(f"c{index}", head_names[index], "VARCHAR", "row_header", path=column.path,
                              src_cols=(column.col,)) for index, column in enumerate(heads)]
    offset = len(heads)
    level_specs = [ColumnSpec(f"c{offset + level}", level_names[level], "VARCHAR", "header_level")
                   for level in range(levels)]
    offset += levels
    rows = structure.data_rows
    head_profiler, value_profiler = Profiler(len(heads)), Profiler(1)
    cells_out = []
    for r in rows:
        head_profiler.add([_value_at(anchors, structure, r, column.col)[:2] for column in heads])
        for column in measures:
            value, text, _ = _value_at(anchors, structure, r, column.col)
            unit = _cell_unit(value, column, structure, r)
            if unit is not None and unit.unit == "%" and value.kind == "number" and isinstance(value.value, Decimal):
                value = Parsed("percent", value.value / 100, value.places + 2)
            value_profiler.add([(value, text)])
            cells_out.append((r, column, value, text, unit))
    head_specs = head_profiler.finish(head_drafts, [None] * len(heads))
    stats = value_profiler.stats[0]
    numbers = stats.kinds["number"] + stats.kinds["percent"]
    value_spec = value_profiler.finish([ColumnSpec(f"c{offset}", LONG_COLUMN_NAMES[0], "VARCHAR", "value")],
                                       [None])[0]
    if value_spec.sql_type.startswith("DECIMAL"):
        # every number of the long value column shares one type (percents are ratios); units are per row
        places = max(stats.places["number"], stats.places["percent"])
        value_spec = replace(value_spec, sql_type=f"DECIMAL(38,{places})", places=places,
                             value_type="integer" if places == 0 else "decimal", unit=None, unit_scale=None,
                             unit_state="not_applicable", unit_scope=None, mixed_units=False,
                             unparsed_count=sum(stats.kinds.values()) - numbers)
    unit_name, scale_name, state_name, kind_name = LONG_COLUMN_NAMES[1:]
    extra = [ColumnSpec(f"c{offset + 1}", unit_name, "VARCHAR", "unit"),
             ColumnSpec(f"c{offset + 2}", scale_name, "DECIMAL(38,0)", "unit_scale"),
             ColumnSpec(f"c{offset + 3}", state_name, "VARCHAR", "unit_state"),
             ColumnSpec(f"c{offset + 4}", kind_name, "VARCHAR", "col_kind")]
    head_values = {r: [convert(spec, *_value_at(anchors, structure, r, column.col)[:2])
                       for spec, column in zip(head_specs, heads, strict=True)] for r in rows}
    records = []
    for index, (r, column, value, text, unit) in enumerate(cells_out):
        hidden, quality = _row_flags(grid, structure, anchors, r)
        path = list(column.path) + [None] * (levels - len(column.path)) if column.path else \
            [column.name] + [None] * (levels - 1)
        if value_spec.sql_type.startswith("DECIMAL"):
            stored = value.value.quantize(Decimal(1).scaleb(-value_spec.places)) \
                if value.is_number and isinstance(value.value, Decimal) else None
        else:
            stored = convert(value_spec, value, text)
        if value.is_number and unit is not None and unit.unit == "%":
            unit_name, unit_scale, state = "%", None, "confirmed"
        elif value.is_number:
            unit_name = unit.unit if unit else None
            unit_scale = unit.scale if unit and unit.scale != 1 else None
            state = "confirmed" if unit else "unconfirmed"
        else:
            unit_name, unit_scale, state = None, None, "not_applicable"
        records.append((index, [r], structure.row_kinds[r], hidden, quality, r, column.col, *head_values[r],
                        *path, stored, unit_name, unit_scale, state, column.kind))
    columns = (*SYSTEM_RECORD_COLUMNS, *LONG_SYSTEM_COLUMNS, *head_specs, *level_specs, value_spec, *extra)
    return columns, tuple(records)


def _cell_unit(value: Parsed, column: Column, structure: TableStructure, row: int) -> Unit | None:
    """Contract 1.6: the narrowest scope wins — cell, column header, row header, caption and notes."""
    if value.kind == "percent":
        return Unit("%", Decimal(1), "cell")
    if value.unit:
        return Unit(value.unit, value.scale or Decimal(1), "cell")
    return column.unit or structure.row_units.get(row) or structure.caption_unit


def cell_rows(grid: TableGrid, structure: TableStructure, anchors=None) -> Iterator[tuple]:
    """The cells layer: every source cell once, with its parsed value and resolved unit."""
    anchors = anchors or grid.anchors()
    header_rows = set(structure.header_rows)
    fragments = grid.fragments
    for cell in grid.cells:
        value = parsed(cell)
        column = structure.columns[cell.col] if cell.col < len(structure.columns) else None
        unit = _cell_unit(value, column, structure, cell.row) if value.is_number and column else None
        number = value.value if value.is_number and isinstance(value.value, Decimal) else None
        if number is not None:
            if abs(number) >= Decimal(10) ** (38 - CELL_NUM_PLACES):
                number = None
            else:
                number = number.quantize(Decimal(1).scaleb(-CELL_NUM_PLACES))
        moment = value.value if value.kind == "datetime" else \
            datetime.combine(value.value, time()) if value.kind == "date" and isinstance(value.value, date) else None
        fragment = next((index for index, part in enumerate(fragments)
                         if part.first_row <= cell.row <= part.last_row), None)
        yield (cell.row, cell.col, cell.row_span, cell.col_span, cell.text, cell.raw, value.kind, number, moment,
               value.value if value.kind == "boolean" else None,
               unit.unit if unit else None, unit.scale if unit and unit.unit != "%" else None,
               ("confirmed" if unit else "unconfirmed") if value.is_number else "not_applicable",
               cell.formula_state, bool(cell.header) or cell.row in header_rows,
               cell.hidden or cell.row in grid.signals.hidden_rows or cell.col in grid.signals.hidden_cols,
               cell.quality, json.dumps(dict(cell.source), ensure_ascii=False, sort_keys=True),
               value.note or cell.note, fragment, search_key(cell.text))


def iter_profile_rows(rows: Iterable[Sequence[tuple[Parsed, str]]], count: int) -> Profiler:
    profiler = Profiler(count)
    for row in rows:
        profiler.add(row)
    return profiler
