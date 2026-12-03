"""XLSX data sheets → datasets (contract 2.5.2 `representation = dataset`, 2.5.8; plan P-17 load path).

A table region whose structure is confirmed (an Excel table or a user-verified region, `xlsx_structure.confirmed`)
with header cells becomes a dataset: one column per region column, named by its header cells (outer header
rows first), rows after the header band. Rows stream into `DatasetStore.append_rows` in batches keyed by their
row range (`rows:<first>-<last>`), so a retried job applies each batch once. The table element keeps its common
skeleton and gets `representation = dataset` with the dataset id (no grid cells); its text is the column list
(2.5.8 "열 구성과 요약"), which the type bundle represents as `table_summary` and `dataset_schema`.

Values (1.6): the stored source value (formula results as cached; a formula without a cached result is
`unknown` with `formula_value_state = not_calculated`); percentages are ratios once; numbers carry the unit read
from their column header only when the header ends with a known unit in parentheses or brackets (e.g. `금액(천원)`
→ unit `원`, scale 1000, `unit_source.scope = column_header`), otherwise `unit_state = unconfirmed`. Totals rows
follow the declared Excel totals count (`total`); a count without declaration stays `uncertain_total`.

Streamed sheets (`parsing.xlsx_stream`, a uniform data sheet beyond the direct-extraction limits): the local read
keeps only the header, the scan and a `ColumnProfile` per column (`stream_region`); the plan takes its columns
from the profiles and `stream_rows` reads the rows again from the source when they are loaded, with the same
`typed` values. The rows never pass through the element list.

Unitless columns (1.6 `unit_state`: omitted or `not_applicable` only where no unit has meaning; 2.5.8
`DatasetColumn.is_identifier` "코드·번호 같은 식별 열"): a column without a header unit is unitless only when its
header names what the numbers are and every number fits that meaning — an identifier (the last header part ends
with 번호·코드·순번·연번·ID·No·Code·Number; every number integral; `is_identifier = true`) or a calendar year (ends
with 연도·년도·Year; every number an integral 1000–9999). Its numbers get `unit_state = not_applicable`. Any
other plain number keeps `unconfirmed`: a quantity, amount or count named without a unit is not evidence of one.
"""
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import coordinate_to_tuple

from indexer.contract.base import canonical_hash
from indexer.contract.common import DatasetId, DocumentId, Generation
from indexer.contract.enums import ElementType
from indexer.contract.model import Dataset, DatasetColumn, DatasetRow, Element, TableExtension, TableFragment
from indexer.contract.values import (
    Origin,
    Provenance,
    RowRange,
    TypedValue,
    UnitSource,
    ValueType,
    as_percent,
)

BATCH_ROWS = 500
_UNIT = re.compile(r"[(\[]\s*([^()\[\]]{1,8}?)\s*[)\]]\s*$")
UNITS: dict[str, tuple[str, Decimal]] = {
    "원": ("원", Decimal(1)), "천원": ("원", Decimal(1000)), "만원": ("원", Decimal(10_000)),
    "백만원": ("원", Decimal(1_000_000)), "억원": ("원", Decimal(100_000_000)),
    "명": ("명", Decimal(1)), "건": ("건", Decimal(1)), "개": ("개", Decimal(1)), "회": ("회", Decimal(1)),
    "kg": ("kg", Decimal(1)), "t": ("t", Decimal(1)), "m": ("m", Decimal(1)), "km": ("km", Decimal(1)),
    "시간": ("시간", Decimal(1)), "일": ("일", Decimal(1)), "%": ("%", Decimal(1)),
}
_IDENTIFIER = re.compile(r"(번호|코드|순번|연번|(?:^|[\s_])(?:id|no\.?|code|number))$", re.IGNORECASE)
_YEAR = re.compile(r"(연도|년도|(?:^|[\s_])year)$", re.IGNORECASE)
_TEMPORAL = {"date": ValueType.DATE, "datetime": ValueType.DATETIME, "time": ValueType.TIME}
_SOURCE = Provenance(origin=Origin.SOURCE, confidence=None)


def region_confirmed(region: Mapping[str, Any]) -> bool:
    """The region is a table whose header cells were confirmed (`xlsx_structure.confirmed`)."""
    return _confirmed(region)


def _confirmed(region: Mapping[str, Any]) -> bool:
    from indexer.xlsx_structure import confirmed

    return region.get("kind") == "table" and bool(region.get("headers")) and confirmed(dict(region))


@dataclass(frozen=True)
class DatasetPlan:
    sheet: str
    a1_range: str
    dataset: Dataset
    rows: list[DatasetRow]  # empty for a streamed sheet: its rows are read at load time (`stream_rows`)
    text: str
    stream: Mapping[str, Any] | None = None  # the stored scan of a streamed sheet
    hidden_rows: list[int] | None = field(default=None)  # row indexes, when not derived from `rows`

    def hidden(self) -> list[int]:
        return self.hidden_rows if self.hidden_rows is not None else [row.row_index for row in self.rows if row.hidden]


def header_unit(name: str) -> tuple[str, Decimal] | None:
    match = _UNIT.search(name)
    return UNITS.get(match.group(1).strip()) if match else None


def typed(cell: Mapping[str, Any] | None, unit: tuple[str, Decimal] | None) -> TypedValue:
    if cell is None or cell.get("hidden_merged"):
        return TypedValue(raw=None, value=None, value_type=ValueType.EMPTY)
    raw = cell.get("display_text")
    if cell.get("formula") and cell.get("cache_status") == "missing":
        return TypedValue(raw=raw, value=None, value_type=ValueType.UNKNOWN, formula_value_state="not_calculated")
    value, kind = cell.get("value"), cell.get("value_type")
    extra: dict = {"formula_value_state": "cached"} if cell.get("formula") else {}
    if kind in (None, "null") or value is None:
        return TypedValue(raw=None, value=None, value_type=ValueType.EMPTY, **extra)
    if kind == "error":
        return TypedValue(raw=raw, value=str(value), value_type=ValueType.ERROR, **extra)
    if kind == "boolean":
        return TypedValue(raw=raw, value=bool(value), value_type=ValueType.BOOLEAN, **extra)
    if kind in _TEMPORAL:
        return TypedValue(raw=raw, value=str(value), value_type=_TEMPORAL[kind], **extra)
    if kind in ("integer", "number", "duration"):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return TypedValue(raw=raw, value=str(value), value_type=ValueType.UNKNOWN, **extra)
        if cell.get("value_category") == "percent_fraction":
            return TypedValue(raw=raw, value=number, value_type=ValueType.PERCENT, unit="%", unit_state="confirmed",
                              unit_source=UnitSource(scope="cell", provenance=_SOURCE), **extra)
        value_type = ValueType.INTEGER if kind == "integer" else ValueType.DECIMAL
        if unit is None:
            return TypedValue(raw=raw, value=number, value_type=value_type, unit_state="unconfirmed", **extra)
        # A `%` header makes the number a percent ratio (`as_percent`, 1.6); a percent-formatted cell was
        # handled above and is never converted again.
        return as_percent(TypedValue(raw=raw, value=number, value_type=value_type, unit=unit[0], scale=unit[1],
                                     unit_state="confirmed",
                                     unit_source=UnitSource(scope="column_header", provenance=_SOURCE), **extra))
    return TypedValue(raw=raw, value=str(value), value_type=ValueType.TEXT, normalized_text=str(value).strip(),
                      **extra)


def _unitless(name: str, numbers: bool, percent: bool, integral: bool, years: bool) -> str | None:
    label = name.split(" > ")[-1].strip()
    if not numbers or percent or not integral:
        return None
    if _IDENTIFIER.search(label):
        return "identifier"
    if _YEAR.search(label) and years:
        return "year"
    return None


def unitless_kind(name: str, values: Sequence[TypedValue]) -> str | None:
    """`identifier`, `year` or None: whether a column without a header unit holds unitless numbers (module doc)."""
    numbers = [value for value in values if value.unit_state == "unconfirmed"]
    return _unitless(name, bool(numbers), any(value.value_type == ValueType.PERCENT for value in values),
                     all(value.value == value.value.to_integral_value() for value in numbers),
                     all(1000 <= value.value <= 9999 for value in numbers))


def _column_type(values: Iterable[TypedValue]) -> ValueType:
    return _type_of({value.value_type for value in values})


def _type_of(seen: Iterable[ValueType]) -> ValueType:
    kinds = {kind for kind in seen if kind not in (ValueType.EMPTY, ValueType.ERROR)}
    if len(kinds) == 1:
        return next(iter(kinds))
    if kinds <= {ValueType.INTEGER, ValueType.DECIMAL} and kinds:
        return ValueType.DECIMAL
    return ValueType.UNKNOWN if kinds else ValueType.EMPTY


def plan_dataset(document_id: DocumentId, generation: Generation, element_id: str, location,
                 region: Mapping[str, Any]) -> DatasetPlan | None:
    if not _confirmed(region):
        return None
    start, end = coordinate_to_tuple(region["start"]), coordinate_to_tuple(region["end"])
    (_, left), (bottom, right) = start, end
    cells = {(cell["row"], cell["column"]): cell for cell in region.get("cells", [])}
    header_rows = sorted({coordinate_to_tuple(address)[0] for address in region["headers"]})
    band = header_rows[-1]
    title_row = coordinate_to_tuple(region["title"])[0] if region.get("title") else None
    first = band + 1
    if title_row == first:
        first += 1
    totals = int(region.get("totals_rows") or 0)
    declared = region.get("totals_rows_basis") == "declared"
    hidden = set(region.get("hidden_rows") or ())
    columns, units = [], {}
    for ordinal, column in enumerate(range(left, right + 1)):
        names = [str(cells[(row, column)].get("display_text") or "").strip() for row in header_rows
                 if (row, column) in cells]
        name = " > ".join(dict.fromkeys(part for part in names if part)) or get_column_letter(column)
        units[ordinal] = header_unit(name)
        columns.append({"ordinal": ordinal, "name": name, "source_column": get_column_letter(column)})
    rows = []
    for index, row in enumerate(range(first, bottom + 1)):
        kind = "data"
        if totals and row > bottom - totals:
            kind = "total" if declared else "uncertain_total"
        values = {ordinal: typed(cells.get((row, left + ordinal)), units[ordinal]) for ordinal in range(len(columns))}
        rows.append(DatasetRow(row_index=index, values=values, source_row=row, row_kind=kind, hidden=row in hidden))
    unitless = {ordinal: found for ordinal in range(len(columns)) if units[ordinal] is None
                and (found := unitless_kind(columns[ordinal]["name"], [row.values[ordinal] for row in rows]))}
    for row in rows:
        for ordinal in unitless:
            if row.values[ordinal].unit_state == "unconfirmed":
                row.values[ordinal] = row.values[ordinal].model_copy(update={"unit_state": "not_applicable"})
    dataset_columns = []
    for column in columns:
        ordinal = column["ordinal"]
        unit = units[ordinal]
        dataset_columns.append(DatasetColumn(
            ordinal=ordinal, name=column["name"], source_column=column["source_column"],
            inferred_type=_column_type([row.values[ordinal] for row in rows if row.row_kind == "data"]),
            is_identifier=unitless.get(ordinal) == "identifier",
            **({"unit": unit[0], "scale": unit[1], "unit_source": UnitSource(scope="column_header",
                                                                             provenance=_SOURCE)} if unit else {})))
    dataset = Dataset(dataset_id=_dataset_id(document_id, generation, element_id), document_id=document_id,
                      generation=generation, source_location=location, columns=dataset_columns, row_count=len(rows),
                      header_row_count=len(header_rows))
    return DatasetPlan(region["sheet"], f"{region['start']}:{region['end']}", dataset, rows,
                       _summary(region, dataset))


def _dataset_id(document_id: DocumentId, generation: Generation, element_id: str) -> DatasetId:
    return DatasetId("ds_" + canonical_hash({"document_id": document_id, "generation": generation,
                                             "element_id": element_id}).removeprefix("sha256:")[:32])


def _summary(region: Mapping[str, Any], dataset: Dataset) -> str:
    """The table element's text: the column list (2.5.8 "열 구성과 요약")."""
    title = region.get("title_text") or region.get("table_name") or region["sheet"]
    return "\n".join([f"{title}: {dataset.row_count}행 × {len(dataset.columns)}열"] + [
        f"{column.name} ({column.inferred_type.value}{', ' + column.unit if column.unit else ''})"
        for column in dataset.columns])


# --- streamed sheets ---------------------------------------------------------------------------------------


class ColumnProfile:
    """What a streamed column's dataset definition needs from all of its values (the facts `_column_type` and
    `unitless_kind` read), accumulated from the `typed` values while the sheet is scanned."""

    def __init__(self, name: str):
        self.name, self.unit = name, header_unit(name)
        self.types: set[ValueType] = set()
        self.numbers = self.percent = False
        self.integral = self.years = True

    def add(self, cell: Mapping[str, Any]) -> None:
        value = typed(cell, self.unit)
        self.types.add(value.value_type)
        if value.value_type == ValueType.PERCENT:
            self.percent = True
        if value.unit_state == "unconfirmed":
            self.numbers = True
            if value.value != value.value.to_integral_value():
                self.integral = False
            if not 1000 <= value.value <= 9999:
                self.years = False

    def unitless(self) -> str | None:
        return None if self.unit else _unitless(self.name, self.numbers, self.percent, self.integral, self.years)

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "types": sorted(kind.value for kind in self.types), "numbers": self.numbers,
                "percent": self.percent, "integral": self.integral, "years": self.years}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "ColumnProfile":
        profile = cls(data["name"])
        profile.types = {ValueType(kind) for kind in data["types"]}
        profile.numbers, profile.percent = data["numbers"], data["percent"]
        profile.integral, profile.years = data["integral"], data["years"]
        return profile


def column_name(cell: Mapping[str, Any]) -> str:
    return str(cell.get("display_text") or "").strip() or str(cell.get("address", ""))


def profiler(profiles: list[ColumnProfile]) -> Callable[[list[dict]], Callable[[int, dict], None]]:
    """The `observe` hook of `WorkbookStream.scan_data_sheet`: one profile per header column, filled in place."""
    def observe(headers: list[dict]) -> Callable[[int, dict], None]:
        profiles[:] = [ColumnProfile(column_name(cell)) for cell in headers]
        return lambda index, cell: profiles[index].add(cell)
    return observe


def stream_region(sheet, profiles: Sequence[ColumnProfile]) -> dict[str, Any]:
    """The `_xlsx_region` of a streamed sheet: confirmed by the row-by-row uniformity check (`xlsx_structure.
    verification` → `uniform_verified`), the header cells only, and the scan to load the rows from."""
    from indexer.parsing.xlsx_stream import data_sheet_to_json

    return {"kind": "table", "origin": "uniform", "status": "verified", "sheet": sheet.name,
            "start": sheet.start, "end": sheet.end, "title": None, "title_text": None,
            "headers": [cell["address"] for cell in sheet.headers], "cells": list(sheet.headers),
            "hidden_rows": [], "totals_rows": 0,
            "stream": {"sheet": data_sheet_to_json(sheet), "columns": [profile.to_json() for profile in profiles]}}


def plan_stream_dataset(document_id: DocumentId, generation: Generation, element_id: str, location,
                        region: Mapping[str, Any]) -> DatasetPlan:
    stream = region["stream"]
    profiles = [ColumnProfile.from_json(item) for item in stream["columns"]]
    left = stream["sheet"]["left"]
    columns = []
    for ordinal, profile in enumerate(profiles):
        columns.append(DatasetColumn(
            ordinal=ordinal, name=profile.name, source_column=get_column_letter(left + ordinal),
            inferred_type=_type_of(profile.types), is_identifier=profile.unitless() == "identifier",
            **({"unit": profile.unit[0], "scale": profile.unit[1],
                "unit_source": UnitSource(scope="column_header", provenance=_SOURCE)} if profile.unit else {})))
    dataset = Dataset(dataset_id=_dataset_id(document_id, generation, element_id), document_id=document_id,
                      generation=generation, source_location=location, columns=columns,
                      row_count=stream["sheet"]["row_count"], header_row_count=1)
    return DatasetPlan(region["sheet"], f"{region['start']}:{region['end']}", dataset, [],
                       _summary(region, dataset), stream=stream)


def stream_rows(rows: Iterable[tuple[int, bool, Mapping[int, Mapping[str, Any]]]], plan: DatasetPlan
                ) -> Iterator[DatasetRow]:
    """The dataset rows of a streamed sheet from `WorkbookStream.iter_data_rows`, typed as `plan_dataset` does."""
    profiles = [ColumnProfile.from_json(item) for item in plan.stream["columns"]]
    left = plan.stream["sheet"]["left"]
    unitless = {ordinal for ordinal, profile in enumerate(profiles) if profile.unitless()}
    for index, (source_row, hidden, cells) in enumerate(rows):
        values = {}
        for ordinal, profile in enumerate(profiles):
            value = typed(cells.get(left + ordinal), profile.unit)
            if ordinal in unitless and value.unit_state == "unconfirmed":
                value = value.model_copy(update={"unit_state": "not_applicable"})
            values[ordinal] = value
        yield DatasetRow(row_index=index, values=values, source_row=source_row, row_kind="data", hidden=hidden)


def dataset_plans(document_id: DocumentId, generation: Generation, elements: Sequence[Element],
                  local_elements: Sequence[Mapping[str, Any]]) -> dict[str, DatasetPlan]:
    """element id → dataset plan, for the table elements built from confirmed XLSX table regions."""
    by_location = {(location.sheet_name, location.a1_range): element for element in elements
                   if element.element_type == ElementType.TABLE for location in element.source_locations[:1]}
    plans = {}
    for item in local_elements:
        region = item.get("_xlsx_region")
        if not isinstance(region, Mapping):
            continue
        element = by_location.get((region.get("sheet"), f"{region.get('start')}:{region.get('end')}"))
        if element is None:
            continue
        if isinstance(region.get("stream"), Mapping):
            plan = plan_stream_dataset(document_id, generation, element.element_id, element.source_locations[0],
                                       region)
        else:
            plan = plan_dataset(document_id, generation, element.element_id, element.source_locations[0], region)
        if plan is not None:
            plans[element.element_id] = plan
    return plans


def as_dataset_element(element: Element, plan: DatasetPlan) -> Element:
    """The table element of a dataset: its header cells and axes only (contract 2.5: the rows are in the dataset),
    the dataset's id and its column summary as text."""
    old = element.extension.data if element.extension else {}
    # The grid keeps the table's own size so that its header cells stay in table coordinates (row 0 = the
    # table's first sheet row); the data rows are the dataset's.
    rows = int(old.get("row_count") or plan.dataset.row_count)
    if plan.stream is not None:  # its element was built from a sample: the size is the sheet's, header to last row
        rows = plan.stream["sheet"]["last_row"] - plan.stream["sheet"]["header_row"] + 1
    extension = TableExtension(
        table_kind=old.get("table_kind", "data"), traits=[], table_complexity=0, row_count=rows,
        column_count=len(plan.dataset.columns),
        **({"caption_element_id": old["caption_element_id"]} if old.get("caption_element_id") else {}),
        fragments=[TableFragment(source_unit_id=element.source_locations[0].source_unit_id,
                                 row_range=RowRange(start_row=0, end_row=max(rows - 1, 0)))],
        cells=[cell for cell in old.get("cells", ()) if cell.get("is_header")], axes=old.get("axes", []),
        sum_checks=[], representation="dataset", dataset_id=plan.dataset.dataset_id,
        hidden_rows=plan.hidden() or None,
        uncertain_total_rows=[row.row_index for row in plan.rows if row.row_kind == "uncertain_total"] or None)
    version = element.extension.version if element.extension else "1.0.0"
    data = element.to_contract() | {"text": plan.text, "extension": {"type": "table", "version": version,
                                                                     "data": extension.to_contract()}}
    return Element.model_validate(data)


def batches(rows: Iterable[DatasetRow], size: int = BATCH_ROWS) -> Iterator[tuple[str, list[DatasetRow]]]:
    chunk: list[DatasetRow] = []
    for row in rows:
        chunk.append(row)
        if len(chunk) == size:
            yield f"rows:{chunk[0].row_index}-{chunk[-1].row_index}", chunk
            chunk = []
    if chunk:
        yield f"rows:{chunk[0].row_index}-{chunk[-1].row_index}", chunk
