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

Unitless columns (1.6 `unit_state`: omitted or `not_applicable` only where no unit has meaning; 2.5.8
`DatasetColumn.is_identifier` "코드·번호 같은 식별 열"): a column without a header unit is unitless only when its
header names what the numbers are and every number fits that meaning — an identifier (the last header part ends
with 번호·코드·순번·연번·ID·No·Code·Number; every number integral; `is_identifier = true`) or a calendar year (ends
with 연도·년도·Year; every number an integral 1000–9999). Its numbers get `unit_state = not_applicable`. Any
other plain number keeps `unconfirmed`: a quantity, amount or count named without a unit is not evidence of one.
"""
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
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


def _confirmed(region: Mapping[str, Any]) -> bool:
    from indexer.xlsx_structure import confirmed

    return region.get("kind") == "table" and bool(region.get("headers")) and confirmed(dict(region))


@dataclass(frozen=True)
class DatasetPlan:
    sheet: str
    a1_range: str
    dataset: Dataset
    rows: list[DatasetRow]
    text: str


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


def unitless_kind(name: str, values: Sequence[TypedValue]) -> str | None:
    """`identifier`, `year` or None: whether a column without a header unit holds unitless numbers (module doc)."""
    label = name.split(" > ")[-1].strip()
    numbers = [value for value in values if value.unit_state == "unconfirmed"]
    if not numbers or any(value.value_type == ValueType.PERCENT for value in values):
        return None
    if not all(value.value == value.value.to_integral_value() for value in numbers):
        return None
    if _IDENTIFIER.search(label):
        return "identifier"
    if _YEAR.search(label) and all(1000 <= value.value <= 9999 for value in numbers):
        return "year"
    return None


def _column_type(values: list[TypedValue]) -> ValueType:
    kinds = {value.value_type for value in values if value.value_type not in (ValueType.EMPTY, ValueType.ERROR)}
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
    dataset_id = DatasetId("ds_" + canonical_hash({"document_id": document_id, "generation": generation,
                                                   "element_id": element_id}).removeprefix("sha256:")[:32])
    dataset = Dataset(dataset_id=dataset_id, document_id=document_id, generation=generation, source_location=location,
                      columns=dataset_columns, row_count=len(rows), header_row_count=len(header_rows))
    title = region.get("title_text") or region.get("table_name") or region["sheet"]
    text = "\n".join([f"{title}: {len(rows)}행 × {len(columns)}열"] + [
        f"{column.name} ({column.inferred_type.value}{', ' + column.unit if column.unit else ''})"
        for column in dataset_columns])
    return DatasetPlan(region["sheet"], f"{region['start']}:{region['end']}", dataset, rows, text)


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
    extension = TableExtension(
        table_kind=old.get("table_kind", "data"), traits=[], table_complexity=0, row_count=rows,
        column_count=len(plan.dataset.columns),
        **({"caption_element_id": old["caption_element_id"]} if old.get("caption_element_id") else {}),
        fragments=[TableFragment(source_unit_id=element.source_locations[0].source_unit_id,
                                 row_range=RowRange(start_row=0, end_row=max(rows - 1, 0)))],
        cells=[cell for cell in old.get("cells", ()) if cell.get("is_header")], axes=old.get("axes", []),
        sum_checks=[], representation="dataset", dataset_id=plan.dataset.dataset_id,
        hidden_rows=[row.row_index for row in plan.rows if row.hidden] or None,
        uncertain_total_rows=[row.row_index for row in plan.rows if row.row_kind == "uncertain_total"] or None)
    version = element.extension.version if element.extension else "1.0.0"
    data = element.to_contract() | {"text": plan.text, "extension": {"type": "table", "version": version,
                                                                     "data": extension.to_contract()}}
    return Element.model_validate(data)


def batches(rows: Sequence[DatasetRow], size: int = BATCH_ROWS) -> Iterator[tuple[str, list[DatasetRow]]]:
    for start in range(0, len(rows), size):
        chunk = list(rows[start:start + size])
        yield f"rows:{chunk[0].row_index}-{chunk[-1].row_index}", chunk
