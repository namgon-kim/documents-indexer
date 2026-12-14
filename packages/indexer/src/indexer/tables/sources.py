"""Grids from what the extraction already holds (design §3.1).

- XLSX regions (`_xlsx_region` of the native reader): typed cell records with merges, the header cells the
  region confirmed, hidden rows and declared totals. Formulas give their stored result (`cached`); a formula
  without a stored result is empty and `not_calculated`.
- Every other format: the cells of the table element built from the table markup (`TableExtension.cells`), so
  each extractor's improvements reach the dataset through its markup.
"""
import re
from collections.abc import Mapping
from typing import Any, Literal

from indexer.contract.model import TableExtension
from indexer.contract.values import QualityStatus
from indexer.tables.grid import GridCell, GridSignals, TableGrid
from indexer.tables.values import EMPTY, Parsed, from_source, parse_text

# `value_type` of a cell record whose source holds text only (CSV, TSV): its value is what `parse_text` reads from
# the shown text, as for the cells of any other table made from text.
SOURCE_TEXT = "source_text"
_A1 = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)$")


def a1(address: str) -> tuple[int, int]:
    """(row, column), both from 1, of an A1 address."""
    match = _A1.match(address.replace("$", "").upper())
    if not match:
        raise ValueError(f"not an A1 address: {address!r}")
    letters, row = match.groups()
    column = 0
    for letter in letters:
        column = column * 26 + ord(letter) - 64
    return int(row), column


def a1_range(ref: str) -> tuple[int, int, int, int]:
    """(top, left, bottom, right) of `A1:C3` (or a single address)."""
    start, _, end = ref.partition(":")
    top, left = a1(start)
    bottom, right = a1(end or start)
    return top, left, bottom, right


def xlsx_parsed(record: Mapping[str, Any]) -> tuple[Parsed, Literal["cached", "not_calculated"] | None]:
    """The value of an XLSX cell record (`value`/`value_type` hold a formula's stored result)."""
    if record.get("value_type") == SOURCE_TEXT:  # a text source (CSV): the value is read from the shown text
        return parse_text(str(record.get("display_text") or "")), None
    formula = bool(record.get("formula"))
    if formula and record.get("cache_status") == "missing":
        return EMPTY, "not_calculated"
    value = from_source(record.get("value_type"), record.get("value"),
                        percent=record.get("value_category") == "percent_fraction")
    return value, "cached" if formula else None


def grid_from_xlsx_region(region: Mapping[str, Any], *, header_confirmed: bool) -> TableGrid:
    """`header_confirmed`: the region's header cells were confirmed (`xlsx_structure.confirmed`); otherwise the
    header band is left to inference."""
    top, left, bottom, right = a1_range(f"{region['start']}:{region['end']}")
    headers = set(region.get("headers") or ()) if header_confirmed else set()
    cells = []
    for record in region.get("cells") or ():
        if record.get("hidden_merged"):
            continue
        row, col = int(record["row"]) - top, int(record["column"]) - left
        if not (0 <= row <= bottom - top and 0 <= col <= right - left):
            continue
        row_span = col_span = 1
        if record.get("merged_range"):
            m_top, m_left, m_bottom, m_right = a1_range(record["merged_range"])
            row_span = min(m_bottom, bottom) - m_top + 1
            col_span = min(m_right, right) - m_left + 1
        value, formula_state = xlsx_parsed(record)
        text = str(record.get("display_text") or "")
        cells.append(GridCell(row=row, col=col, row_span=max(1, row_span), col_span=max(1, col_span),
                              text="" if formula_state == "not_calculated" else text,
                              raw=None if record.get("value") is None else str(record.get("value")),
                              typed=value, header=True if record.get("address") in headers else None,
                              source={"sheet": region.get("sheet"), "a1": record.get("address")},
                              formula_state=formula_state))
    hidden = frozenset(row - top for row in region.get("hidden_rows") or () if top <= row <= bottom)
    declared = int(region.get("totals_rows") or 0) if region.get("totals_rows_basis") == "declared" else 0
    signals = GridSignals(header_rows=None, totals_rows=declared, hidden_rows=hidden)
    return TableGrid(rows=bottom - top + 1, cols=right - left + 1, cells=tuple(cells), origin="source",
                     route="native", caption=region.get("title_text") or region.get("table_name"),
                     location={"sheet": region.get("sheet"), "a1_range": f"{region['start']}:{region['end']}"},
                     signals=signals)


def grid_from_element(extension: TableExtension, *, origin: Literal["source", "parser"], route: str | None = None,
                      provider: str | None = None, caption: str | None = None,
                      location: Mapping[str, Any] | None = None, page: int | None = None) -> TableGrid:
    cells = []
    for cell in extension.cells:
        value = cell.value
        text = value.raw if value.raw is not None else ("" if value.value is None else str(value.value))
        degraded = cell.quality_status in (QualityStatus.DEGRADED, QualityStatus.UNPROCESSED) or origin == "parser"
        source: dict[str, Any] = {"tr": cell.row, "tc": cell.col}
        if page is not None:
            source["page"] = page
        if cell.source_cell is not None:
            source |= cell.source_cell.to_contract()
        cells.append(GridCell(row=cell.row, col=cell.col, row_span=cell.row_span, col_span=cell.col_span,
                              text=text, header=True if cell.is_header else None, source=source,
                              quality="degraded" if degraded else "accepted", note=cell.note))
    hidden = frozenset(extension.hidden_rows or ())
    return TableGrid(rows=extension.row_count, cols=extension.column_count, cells=tuple(cells), origin=origin,
                     route=route, provider=provider, caption=caption, location=dict(location or {}),
                     signals=GridSignals(hidden_rows=hidden))
