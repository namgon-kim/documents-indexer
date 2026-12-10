"""XLSX helpers the table datasets keep from the earlier load path (design table-datasets §14).

- `region_confirmed`: whether a native region's header cells were confirmed (`xlsx_structure.confirmed`); a
  confirmed region gives its header cells as source headers to the dataset grid (`tables.sources`).
- Streamed sheets (`parsing.xlsx_stream`, a uniform data sheet beyond the direct-extraction limits): the local read
  keeps only the header, the scan and a `ColumnProfile` per column (`stream_region`, `profiler`); the dataset
  builder reads the rows again from the source (`datasets.build.StreamSource`).
"""
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from indexer.contract.values import (
    Origin,
    Provenance,
    TypedValue,
    UnitSource,
    ValueType,
    as_percent,
)
from indexer.tables.sources import SOURCE_TEXT
from indexer.tables.values import parse_text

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


def header_unit(name: str) -> tuple[str, Decimal] | None:
    match = _UNIT.search(name)
    return UNITS.get(match.group(1).strip()) if match else None


def _from_text(cell: Mapping[str, Any]) -> Mapping[str, Any]:
    """The typed record of a text source's cell (`SOURCE_TEXT`): what `parse_text` reads from its shown text."""
    parsed = parse_text(str(cell.get("display_text") or ""))
    kind = parsed.kind
    base = {**cell, "value": parsed.value, "value_category": None}
    if kind == "empty":
        return {**base, "value": None, "value_type": "null"}
    if kind == "number":
        return {**base, "value_type": "integer" if parsed.places == 0 else "number"}
    if kind == "percent":
        return {**base, "value_type": "number", "value_category": "percent_fraction"}
    if kind in ("date", "datetime", "time"):
        return {**base, "value": parsed.value.isoformat(), "value_type": kind}
    if kind == "boolean":
        return {**base, "value_type": "boolean"}
    return {**base, "value": str(parsed.value), "value_type": "string"}


def typed(cell: Mapping[str, Any] | None, unit: tuple[str, Decimal] | None) -> TypedValue:
    if cell is not None and cell.get("value_type") == SOURCE_TEXT:
        cell = _from_text(cell)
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


