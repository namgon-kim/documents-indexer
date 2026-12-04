"""Deterministic structure analysis of a `TableGrid` (design §4). No model call.

The header band comes from the source when it marks header cells or declares header rows (`source`); otherwise it
is inferred from where the column types change below text rows, or, for a table of text only, from a first row of
distinct labels that do not repeat below (`inferred`). Total rows are labelled (합계, 소계, total, ...) and then
checked by arithmetic against the rows above them or, for a total placed above its rows, the rows below:
verified rows are `total`, labelled rows that do not add up either way are `uncertain_total`.
Units follow contract 1.6: the narrowest scope wins (cell > column header > row header > caption and notes).
"""
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from indexer.tables.grid import GridCell, TableGrid
from indexer.tables.values import EMPTY, UNITS, Parsed, normalize, parse_text

Shape = Literal["records", "cross_tab", "key_value", "irregular"]
State = Literal["source", "inferred", "unresolved"]
RowKind = Literal["data", "total", "uncertain_total", "header", "title", "blank", "repeated_header"]

STRUCTURE_RULES_VERSION = "tables-structure-2"
MAX_HEADER_ROWS = 5
MAX_ROW_HEADER_COLS = 3
NUMERIC_SHARE = Decimal("0.95")
_TOTAL = re.compile(r"^(?:총?합계|총계|계|소계|누계|전체|total|subtotal|sub-total|grandtotal)$")
_HEADER_UNIT = re.compile(r"[(\[]\s*(?:단위\s*[:：]?\s*)?([^()\[\]]{1,8}?)\s*[)\]]\s*$")
_NOTE_UNIT = re.compile(r"단위\s*[:：]?\s*([^\s,;)\]]{1,8})")
_UNIT_LABEL = re.compile(r"^(?:단위|unit|units)$", re.IGNORECASE)


@dataclass(frozen=True)
class Unit:
    unit: str
    scale: Decimal
    scope: Literal["cell", "column_header", "row_header", "caption", "note"]


@dataclass(frozen=True)
class Column:
    col: int                       # grid column
    path: tuple[str, ...]          # header texts from top to bottom
    name: str                      # unique display name
    unit: Unit | None
    row_header: bool = False
    kind: Literal["data", "total", "uncertain_total"] = "data"   # cross tables: total columns


@dataclass(frozen=True)
class TableStructure:
    shape: Shape
    state: State
    header_rows: tuple[int, ...]
    header_source: Literal["source", "inferred", "none"]
    columns: tuple[Column, ...]
    row_kinds: tuple[RowKind, ...]                 # one per grid row
    caption: str | None
    caption_unit: Unit | None
    row_units: dict[int, Unit] = field(default_factory=dict)    # grid row → unit of its row-header label
    reasons: tuple[str, ...] = ()
    rules_version: str = STRUCTURE_RULES_VERSION

    @property
    def data_rows(self) -> list[int]:
        return [row for row, kind in enumerate(self.row_kinds) if kind in ("data", "total", "uncertain_total")]

    @property
    def row_header_cols(self) -> list[int]:
        return [column.col for column in self.columns if column.row_header]


def parsed(cell: GridCell | None) -> Parsed:
    if cell is None:
        return EMPTY
    return cell.typed if cell.typed is not None else parse_text(cell.text)


def label(text: str) -> str:
    return re.sub(r"\s+", " ", normalize(text)).strip()


def unit_of(text: str, *, scope: Literal["column_header", "row_header", "caption", "note"]) -> Unit | None:
    match = (_HEADER_UNIT if scope in ("column_header", "row_header") else _NOTE_UNIT).search(normalize(text))
    if not match:
        return None
    found = UNITS.get(match.group(1).strip())
    return Unit(found[0], found[1], scope) if found else None


def is_total_label(text: str) -> bool:
    key = re.sub(r"[\s\[\]()·.:]", "", normalize(text)).casefold()
    return bool(key) and bool(_TOTAL.match(key))


def analyze(grid: TableGrid) -> TableStructure:
    anchors = grid.anchors()
    values = [[parsed(cell) for cell in row] for row in anchors]
    kinds: list[RowKind] = ["data"] * grid.rows
    reasons: list[str] = []
    for r in range(grid.rows):
        if all(values[r][c].kind == "empty" for c in range(grid.cols)):
            kinds[r] = "blank"
    caption = grid.caption
    start = _first_content_row(kinds)
    if start is not None and _is_title(anchors, start, grid) and _next_content_row(kinds, start) is not None:
        kinds[start] = "title"
        caption = caption or label(anchors[start][0].text)
        start = _next_content_row(kinds, start)
    numeric_cols = _numeric_columns(values, kinds, grid.cols)
    band, source = _header_band(grid, anchors, values, kinds, start, numeric_cols)
    for row in band:
        kinds[row] = "header"
    if band:
        numeric_cols = _numeric_columns(values, kinds, grid.cols)
    paths = _paths(anchors, band, grid.cols)
    leaves = [path[-1].casefold() if path else "" for path in paths]
    for r in range(grid.rows):
        if kinds[r] == "data" and band and _repeats_header(anchors[r], leaves):
            kinds[r] = "repeated_header"
    row_headers = _row_header_columns(grid, anchors, values, kinds, numeric_cols)
    caption_unit = None
    for text in [caption or "", *grid.signals.unit_notes]:
        caption_unit = caption_unit or unit_of(text, scope="note" if text != caption else "caption")
    names = _unique_names(paths)
    columns = [Column(col=c, path=paths[c], name=names[c],
                      unit=_column_unit(paths[c]), row_header=c in row_headers) for c in range(grid.cols)]
    unit_cols = _unit_columns(anchors, kinds, paths, row_headers)
    row_units = {r: unit for r in range(grid.rows) if kinds[r] == "data"
                 for unit in [_row_unit(anchors[r], row_headers, unit_cols)] if unit}
    _mark_totals(grid, anchors, values, kinds, row_headers, numeric_cols, reasons)
    shape = _shape(grid, anchors, values, kinds, band, columns, row_headers, numeric_cols, row_units)
    if band:
        columns = _total_columns(columns, values, kinds, numeric_cols, band)
    data = [r for r, kind in enumerate(kinds) if kind in ("data", "total", "uncertain_total")]
    if shape == "irregular":
        state: State = "unresolved"
        reasons.append("irregular_layout")
    elif source == "source":
        state = "source"
    else:
        state = "inferred"
    if not data:
        state, shape = "unresolved", "irregular"
        reasons.append("no_data_rows")
    return TableStructure(shape=shape, state=state, header_rows=tuple(band), header_source=source,
                          columns=tuple(columns), row_kinds=tuple(kinds), caption=caption,
                          caption_unit=caption_unit, row_units=row_units, reasons=tuple(reasons))


def _first_content_row(kinds: Sequence[RowKind]) -> int | None:
    return next((r for r, kind in enumerate(kinds) if kind == "data"), None)


def _next_content_row(kinds: Sequence[RowKind], after: int) -> int | None:
    return next((r for r in range(after + 1, len(kinds)) if kinds[r] == "data"), None)


def _is_title(anchors, row: int, grid: TableGrid) -> bool:
    """A first row holding one text: a merged cell across the table, or one cell with the rest empty."""
    cells = [cell for cell in _row_cells(anchors[row]) if cell.text.strip()]
    if grid.cols < 3 or len(cells) != 1:
        return False
    cell = cells[0]
    return cell.row_span == 1 and parsed(cell).kind == "text" and (cell.col_span >= grid.cols or cell.col == 0)


def _numeric_columns(values, kinds, cols: int) -> set[int]:
    found = set()
    for c in range(cols):
        seen = [values[r][c] for r in range(len(kinds)) if kinds[r] == "data" and values[r][c].kind != "empty"]
        if seen and Decimal(sum(1 for value in seen if value.is_number)) / len(seen) >= NUMERIC_SHARE:
            found.add(c)
    return found


def _typed_columns(values, kinds, cols: int, rows: Sequence[int]) -> set[int]:
    """Columns whose values below the given rows are mostly not text (numbers, dates, booleans)."""
    found = set()
    for c in range(cols):
        seen = [values[r][c] for r in rows if values[r][c].kind != "empty"]
        if seen and Decimal(sum(1 for value in seen if value.kind != "text")) / len(seen) >= NUMERIC_SHARE:
            found.add(c)
    return found


def _header_band(grid, anchors, values, kinds, start, numeric_cols) -> tuple[list[int], str]:
    if start is None:
        return [], "none"
    content = [r for r in range(start, grid.rows) if kinds[r] == "data"]
    declared = grid.signals.header_rows
    if declared:
        return content[:min(declared, MAX_HEADER_ROWS, max(0, len(content) - 1))], "source"
    marked = []
    for r in content[:MAX_HEADER_ROWS]:
        cells = [cell for cell in _row_cells(anchors[r]) if cell.text.strip()]
        if cells and all(cell.header and cell.scope != "row" for cell in cells):
            marked.append(r)
        else:
            break
    if marked and len(marked) < len(content):
        return marked, "source"
    # inferred: text rows on top of rows whose column types differ
    band = []
    for index, r in enumerate(content[:MAX_HEADER_ROWS]):
        below = content[index + 1:]
        if not below:
            break
        row_values = values[r]
        if any(value.kind not in ("text", "empty") for value in row_values):
            break
        typed_below = _typed_columns(values, kinds, grid.cols, below)
        if not typed_below:
            break
        if any(row_values[c].kind == "empty" for c in typed_below):
            break
        band.append(r)
        if not _typed_columns(values, kinds, grid.cols, below[:1]) & typed_below:
            continue
        break
    if band:
        return band, "inferred"
    if _period_header(grid, anchors, values, content):
        return [content[0]], "inferred"
    if numeric_cols or len(content) < 2:
        return [], "none"
    # a table of text only: a first row of distinct labels that never repeat below
    first = [label(cell.text) for cell in anchors[content[0]] if cell is not None]
    cells = [anchors[content[0]][c] for c in range(grid.cols)]
    if any(cell is None or not cell.text.strip() for cell in cells):
        return [], "none"
    distinct = len({id(cell) for cell in cells}) == len({text.casefold() for text in first})
    repeated = any(label(anchors[r][c].text).casefold() == label(cells[c].text).casefold()
                   for r in content[1:] for c in range(grid.cols) if anchors[r][c] is not None)
    if _key_value_like(values, content, grid.cols):
        return [], "none"
    return ([content[0]], "inferred") if distinct and not repeated else ([], "none")


def _period_header(grid, anchors, values, content: Sequence[int]) -> bool:
    """A first row of periods (years, months, quarters) over numbers: `지역 | 2019 | 2020`."""
    if len(content) < 2:
        return False
    first = values[content[0]]
    periods = [c for c in range(grid.cols) if first[c].kind != "empty" and _period(anchors[content[0]][c].text)]
    if len(periods) < 2 or any(first[c].kind not in ("text", "empty") for c in range(grid.cols) if c not in periods):
        return False
    below = content[1:]
    for c in periods:
        seen = [values[r][c] for r in below if values[r][c].kind != "empty"]
        if not seen or not all(value.is_number for value in seen):
            return False
        if all(_period(anchors[r][c].text) for r in below if values[r][c].kind != "empty"):
            return False
    return True


def _key_value_like(values, content: Sequence[int], cols: int) -> bool:
    """Two used columns, unique labels on the left and values of several kinds on the right."""
    used = [c for c in range(cols) if any(values[r][c].kind != "empty" for r in content)]
    if len(used) != 2:
        return False
    keys = [values[r][used[0]] for r in content]
    if any(key.kind != "text" for key in keys) or len({str(key.value).casefold() for key in keys}) != len(keys):
        return False
    return len({values[r][used[1]].kind for r in content if values[r][used[1]].kind != "empty"}) >= 2


def _row_cells(row: Sequence[GridCell | None]) -> list[GridCell]:
    seen, cells = set(), []
    for cell in row:
        if cell is not None and id(cell) not in seen:
            seen.add(id(cell))
            cells.append(cell)
    return cells


def _paths(anchors, band: Sequence[int], cols: int) -> list[tuple[str, ...]]:
    paths = []
    for c in range(cols):
        path: list[str] = []
        last = None
        for r in band:
            cell = anchors[r][c]
            if cell is None or cell is last:
                continue
            last = cell
            text = label(cell.text)
            if text and (not path or path[-1] != text):
                path.append(text)
        paths.append(tuple(path))
    return paths


def _unique_names(paths: Sequence[tuple[str, ...]]) -> list[str]:
    names, seen = [], {}
    for c, path in enumerate(paths):
        name = " > ".join(path) if path else f"열{c + 1}"
        key = unicodedata.normalize("NFC", name).casefold()
        seen[key] = seen.get(key, 0) + 1
        names.append(name if seen[key] == 1 else f"{name} #{seen[key]}")
    return names


def _repeats_header(row: Sequence[GridCell | None], leaves: Sequence[str]) -> bool:
    texts = [label(cell.text).casefold() if cell is not None else "" for cell in row]
    pairs = [(text, leaf) for text, leaf in zip(texts, leaves, strict=False) if leaf]
    return bool(pairs) and all(text == leaf for text, leaf in pairs)


def _row_header_columns(grid, anchors, values, kinds, numeric_cols) -> set[int]:
    data = [r for r, kind in enumerate(kinds) if kind == "data"]
    marked = {c for r in data for c in range(grid.cols)
              if anchors[r][c] is not None and (anchors[r][c].scope == "row" or anchors[r][c].header)}
    if marked:
        return {c for c in marked if c < MAX_ROW_HEADER_COLS or c not in numeric_cols}
    if not numeric_cols:
        return set()
    found = set()
    for c in range(min(MAX_ROW_HEADER_COLS, grid.cols)):
        if c in numeric_cols or c > min(numeric_cols):
            break
        seen = [values[r][c] for r in data if values[r][c].kind != "empty"]
        if not seen or any(value.kind != "text" for value in seen):
            break
        found.add(c)
    return found


def _column_unit(path: Sequence[str]) -> Unit | None:
    for text in reversed(path):
        unit = unit_of(text, scope="column_header")
        if unit:
            return unit
    return None


def _unit_word(text: str) -> Unit | None:
    """A cell holding only a unit word (`억원`, `명`, `(천원)`) as the unit of its row."""
    found = UNITS.get(label(text)) if text else None
    return Unit(found[0], found[1], "row_header") if found else unit_of(text or "", scope="row_header")


def _unit_columns(anchors, kinds, paths, row_headers: set[int]) -> list[int]:
    """Row-header columns that state each row's unit (`구분 | 단위 | 2022 | 2023`): headed `단위` (unit), or whose
    every filled data cell is a unit word."""
    data = [r for r, kind in enumerate(kinds) if kind == "data"]
    found = []
    for c in sorted(row_headers):
        texts = [anchors[r][c].text for r in data if anchors[r][c] is not None and anchors[r][c].col == c
                 and anchors[r][c].text.strip()]
        headed = bool(paths[c]) and bool(_UNIT_LABEL.match(label(paths[c][-1])))
        if texts and (headed or all(_unit_word(text) for text in texts)):
            found.append(c)
    return found


def _row_unit(row: Sequence[GridCell | None], row_headers: set[int], unit_cols: Sequence[int] = ()) -> Unit | None:
    """The unit a row's header states: a unit in parentheses after its label (`매출(억원)`), else the cell of a
    unit column (`단위` → `억원`)."""
    for c in sorted(set(row_headers) - set(unit_cols), reverse=True):
        cell = row[c] if c < len(row) else None
        unit = unit_of(cell.text, scope="row_header") if cell is not None else None
        if unit:
            return unit
    for c in unit_cols:
        cell = row[c] if c < len(row) else None
        unit = _unit_word(cell.text) if cell is not None else None
        if unit:
            return unit
    return None


def _row_label(anchors_row, row_headers: set[int]) -> str:
    for c in sorted(row_headers) or [0]:
        cell = anchors_row[c] if c < len(anchors_row) else None
        if cell is not None and cell.text.strip():
            return cell.text
    return ""


def _same(a: Decimal, b: Decimal, places: int) -> bool:
    quantum = Decimal(1).scaleb(-places)
    return a.quantize(quantum) == b.quantize(quantum)


def _mark_totals(grid, anchors, values, kinds, row_headers, numeric_cols, reasons) -> None:
    data = [r for r, kind in enumerate(kinds) if kind == "data"]
    declared = grid.signals.totals_rows
    for r in data[len(data) - declared:] if declared else ():
        kinds[r] = "total"
    labelled = [r for r in data if kinds[r] == "data" and is_total_label(_row_label(anchors[r], row_headers))]
    if not labelled:
        return
    measures = sorted(numeric_cols - row_headers)
    totals = set(labelled)
    plain = [r for r in data if r not in totals and kinds[r] == "data"]
    previous = None
    subtotals: list[int] = []
    for r in labelled:
        segment = [x for x in plain if (previous is None or x > previous) and x < r]
        everything = [x for x in plain if x < r]
        candidates = [segment, everything] + ([subtotals] if subtotals else [])
        verified = _adds_up(values, r, measures, candidates)
        kinds[r] = "total" if verified is not None else "uncertain_total"
        if kinds[r] == "uncertain_total":
            reasons.append(f"total_unverified:{r}")
        if verified is segment and segment is not everything:
            subtotals.append(r)
        previous = r
    # a total above its rows (common in statistics tables): the rows below it up to the next total, all rows below
    # it, or the verified totals below it
    for index, r in enumerate(labelled):
        if kinds[r] != "uncertain_total":
            continue
        following = labelled[index + 1] if index + 1 < len(labelled) else None
        segment = [x for x in plain if x > r and (following is None or x < following)]
        below = [x for x in plain if x > r]
        later = [x for x in labelled if x > r and kinds[x] == "total"]
        if _adds_up(values, r, measures, [segment, below] + ([later] if later else [])) is not None:
            kinds[r] = "total"
            reasons.remove(f"total_unverified:{r}")


def _adds_up(values, row: int, measures: Sequence[int], candidates: Sequence[Sequence[int]]):
    for rows in candidates:
        if not rows:
            continue
        checked = 0
        for c in measures:
            total = values[row][c]
            if not total.is_number:
                continue
            parts = [values[r][c] for r in rows if values[r][c].is_number]
            places = max([total.places, *(part.places for part in parts)])
            if not _same(sum((part.value for part in parts), Decimal(0)), total.value, places):
                break
            checked += 1
        else:
            if checked:
                return rows
    return None


def _shape(grid, anchors, values, kinds, band, columns, row_headers, numeric_cols, row_units) -> Shape:
    data = [r for r, kind in enumerate(kinds) if kind in ("data", "total", "uncertain_total")]
    used = [c for c in range(grid.cols) if any(values[r][c].kind != "empty" for r in data)]
    if not data or not used:
        return "irregular"
    spanning = sum(1 for r in data for cell in _row_cells(anchors[r]) if cell.col_span > 1 and cell.row == r)
    if spanning > max(2, len(data) // 3):
        return "irregular"
    if not band and len(used) == 2 and _key_value_like(values, data, grid.cols):
        keys = [label(anchors[r][used[0]].text).casefold() for r in data]
        if len(set(keys)) == len(keys):
            return "key_value"
    measures = [c for c in sorted(numeric_cols) if c not in row_headers]
    if row_headers and len(measures) >= 2:
        if len({unit.unit for unit in row_units.values()}) >= 2:
            return "cross_tab"
        leaves = [columns[c].path[-1] if columns[c].path else "" for c in measures]
        if len(band) >= 2 and len(set(leaves)) < len(leaves):
            return "cross_tab"
        if leaves and all(parse_text(leaf).kind in ("number", "date") or _period(leaf) for leaf in leaves):
            return "cross_tab"
    return "records"


_PERIOD = re.compile(r"^(?:\d{4}\s*년?(?:\s*\d{1,2}\s*월)?|\d{1,2}\s*월|\d{4}\s*[-./]\s*\d{1,2}|[1-4]\s*분기|q[1-4])$",
                     re.IGNORECASE)


def _period(text: str) -> bool:
    return bool(_PERIOD.match(normalize(text)))


def _total_columns(columns, values, kinds, numeric_cols, band) -> list[Column]:
    """Cross tables: a total column is labelled and equals the sum of the other columns of its group."""
    data = [r for r, kind in enumerate(kinds) if kind == "data"]
    updated = list(columns)
    for column in columns:
        if column.col not in numeric_cols or not column.path or not is_total_label(column.path[-1]):
            continue
        group = column.path[:-1]
        parts = [other.col for other in columns if other.col in numeric_cols and other.col != column.col
                 and other.path[:-1] == group and not is_total_label(other.path[-1] if other.path else "")]
        verified = bool(parts) and all(
            _same(sum((values[r][c].value for c in parts if values[r][c].is_number), Decimal(0)),
                  values[r][column.col].value,
                  max([values[r][column.col].places, *(values[r][c].places for c in parts)]))
            for r in data if values[r][column.col].is_number)
        updated[column.col] = Column(col=column.col, path=column.path, name=column.name, unit=column.unit,
                                     row_header=column.row_header,
                                     kind="total" if verified else "uncertain_total")
    return updated
