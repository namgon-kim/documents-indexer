"""Streaming reads of XLSX worksheets (design 3.4 T4 "대용량", 4.3 "XLSX: SAX 방식 스트리밍 읽기").

The workbook loader used by direct extraction materializes every cell, so it is bounded (`office_inspection.
SheetLimits`). A data sheet larger than that is read here instead, from the worksheet XML as a stream, without
ever holding the sheet in memory:

- `measure` counts a sheet's extent (rows, columns, cell elements, merges) to decide which route reads it;
- `scan_data_sheet` checks that a sheet is a uniform data sheet and collects what the dataset needs before any
  row is loaded (header, row count, a sample for the security assessment; column statistics through `observe`);
- `iter_data_rows` yields the data rows of a scanned sheet, for loading in batches.

Uniform data sheet: the first non-empty row is the header and holds a non-empty text in every column from its
first to its last cell; there are no merged cells; no later row has a value outside the header's columns. Rows
without any value are skipped (their sheet row number is kept on the others). Anything else is not uniform
(`NotUniform`, with the reason), so it is never loaded as a dataset by guess (design: "균일 여부를 확인하지 못하면
일반 표의 분할 처리 또는 검토로 보낸다").

Cell values follow the direct extraction's typing (`xlsx_source.decode_raw`, `typed_value`, `xlsx_format.render`,
`value_category`): number formats from `styles.xml` decide dates, times and percentages; a formula keeps its
stored result and is `cache_status = missing` without one.
"""
import io
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl.styles.numbers import BUILTIN_FORMATS
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900

from indexer.office_inspection import (
    CELL_ADDRESS,
    MAIN,
    MAX_EXCEL_COLUMNS,
    MAX_EXCEL_ROWS,
    REL,
    _relationships,
    _xml,
)
from indexer.parsing.xlsx_format import render, value_category
from indexer.parsing.xlsx_source import decode_raw, typed_value

SAMPLE_ROWS = 20
_PREFIX_BYTES = 65536
_C, _V, _F, _T, _IS, _R, _ROW = (f"{MAIN}{name}" for name in ("c", "v", "f", "t", "is", "r", "row"))


class NotUniform(ValueError):
    """The sheet is not a uniform data sheet (the message says why, without cell content)."""


@dataclass(frozen=True)
class SheetPart:
    name: str
    target: str  # worksheet part inside the package
    size: int  # uncompressed bytes of the part


@dataclass(frozen=True)
class SheetExtent:
    max_row: int
    max_col: int
    cell_elements: int
    merges: int


@dataclass(frozen=True)
class DataSheet:
    """A scanned uniform data sheet."""
    name: str
    target: str
    header_row: int
    left: int
    right: int
    last_row: int
    row_count: int  # data rows with at least one value
    hidden_count: int
    headers: list[dict]  # cell records of the header row
    sample: list[tuple[int, dict[int, dict]]]  # first data rows: (sheet row, column → cell record)

    @property
    def start(self) -> str:
        return f"{get_column_letter(self.left)}{max(self.header_row, 1)}"  # no header row (0): the data starts at 1

    @property
    def end(self) -> str:
        return f"{get_column_letter(self.right)}{self.last_row}"


class WorkbookStream:
    """One open package: the sheet list, shared strings and number formats, read once."""

    def __init__(self, path):
        self._archive = ZipFile(path)
        try:
            workbook = _xml(self._archive, "xl/workbook.xml")
            relations = _relationships(self._archive, "xl/_rels/workbook.xml.rels", "xl")
            properties = workbook.find(f"{MAIN}workbookPr")
            date1904 = properties is not None and properties.get("date1904", "").lower() in ("1", "true")
            self.epoch = CALENDAR_MAC_1904 if date1904 else CALENDAR_WINDOWS_1900
            self.sheets: list[SheetPart] = []
            for node in workbook.findall(f"{MAIN}sheets/{MAIN}sheet"):
                target = relations.get(node.get(REL))
                if not node.get("name") or target is None or target not in self._archive.namelist():
                    raise ValueError("시트 정보를 확인할 수 없습니다")
                self.sheets.append(SheetPart(node.get("name"), target, self._archive.getinfo(target).file_size))
            self._shared = self._shared_strings()
            self._formats = self._number_formats()
        except Exception:
            self._archive.close()
            raise

    def close(self) -> None:
        self._archive.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    # --- package parts ---------------------------------------------------------------------------------

    def _events(self, name: str, events=("end",)):
        """Parse a part as a stream. Declarations are refused as in `office_inspection._read_part`."""
        with self._archive.open(name) as stream:
            prefix = stream.read(_PREFIX_BYTES)
            if b"<!DOCTYPE" in prefix.upper() or b"<!ENTITY" in prefix.upper():
                raise ValueError("원본 구조 파일에 지원하지 않는 선언이 있습니다")
        stream = self._archive.open(name)
        try:
            yield from ElementTree.iterparse(stream, events=events)
        finally:
            stream.close()

    def _shared_strings(self) -> list[str]:
        if "xl/sharedStrings.xml" not in self._archive.namelist():
            return []
        strings = []
        for _, element in self._events("xl/sharedStrings.xml"):
            if element.tag == f"{MAIN}si":
                parts = [node.text or "" for node in (*element.findall(_T), *element.findall(f"{_R}/{_T}"))]
                strings.append("".join(parts))
                element.clear()
        return strings

    def _number_formats(self) -> list[tuple[str, int]]:
        """Cell style index → (number format code, number format id)."""
        if "xl/styles.xml" not in self._archive.namelist():
            return []
        root = _xml(self._archive, "xl/styles.xml")
        custom = {int(node.get("numFmtId")): node.get("formatCode", "General")
                  for node in root.findall(f"{MAIN}numFmts/{MAIN}numFmt") if node.get("numFmtId", "").isdigit()}
        formats = []
        for xf in root.findall(f"{MAIN}cellXfs/{MAIN}xf"):
            number = int(xf.get("numFmtId") or 0)
            formats.append((custom.get(number) or BUILTIN_FORMATS.get(number, "General"), number))
        return formats

    # --- cells -----------------------------------------------------------------------------------------

    def _cell(self, element, row: int, col: int) -> dict | None:
        """The cell record of one `<c>` (the fields `datasets.typed` reads), or None for a cell without value."""
        kind = element.get("t", "n")
        formula = element.find(_F) is not None
        value_node = element.find(_V)
        raw = value_node.text if value_node is not None else None
        if raw == "":
            raw = None
        if kind == "inlineStr":
            node = element.find(_IS)
            raw = "".join(text.text or "" for text in node.iter(_T)) if node is not None else None
        elif kind == "s" and raw is not None:
            raw = self._shared[int(raw)]
        if raw is None and not formula:
            return None
        style = element.get("s")
        code, number = (self._formats[int(style)] if style and style.isdigit() and int(style) < len(self._formats)
                        else ("General", 0))
        value = decode_raw(raw, kind, code, self.epoch) if kind in ("b", "d", "n") else raw
        value, value_type = typed_value(value, "e" if kind == "e" else None)
        if formula and raw is None:
            display = "계산값 없음"
        else:
            display = render(value, value_type, code, number)[0]
        return {"row": row, "column": col, "address": f"{get_column_letter(col)}{row}", "value": value,
                "value_type": value_type, "value_category": value_category(code, value_type),
                "formula": formula, "cache_status": ("missing" if raw is None else "stored") if formula else None,
                "display_text": display, "text": display, "hidden_merged": False, "merged_range": None}

    def _rows(self, part: SheetPart, *, values: bool = True) -> Iterator[tuple[int, bool, list]]:
        """(sheet row, hidden, [(column, `<c>` element or cell record)]) in sheet order; raises on bad addresses.
        Merge ranges come after the cell data; `merges` counts them once the stream is read."""
        self.merges = 0
        row_number, seen_rows, sheet_data = 0, 0, None
        for event, element in self._events(part.target, ("start", "end")):
            tag = element.tag
            if event == "start":
                if tag == f"{MAIN}sheetData":
                    sheet_data = element
                continue
            if tag == _ROW:
                address = element.get("r")
                row_number = int(address) if address and address.isdigit() else row_number + 1
                if not 1 <= row_number <= MAX_EXCEL_ROWS or row_number <= seen_rows:
                    raise ValueError("행 번호가 올바르지 않습니다")
                seen_rows = row_number
                cells, col = [], 0
                for cell in element.iter(_C):
                    address = cell.get("r")
                    if address:
                        if not CELL_ADDRESS.fullmatch(address):
                            raise ValueError("셀 주소가 올바르지 않습니다")
                        at_row, at_col = coordinate_to_tuple(address.upper())
                        if at_row != row_number or at_col <= col:
                            raise ValueError("셀 주소가 행 위치와 맞지 않습니다")
                        col = at_col
                    else:
                        col += 1
                    if col > MAX_EXCEL_COLUMNS:
                        raise ValueError("셀 주소가 올바르지 않습니다")
                    cells.append((col, self._cell(cell, row_number, col) if values else cell))
                hidden = element.get("hidden", "").lower() in ("1", "true")
                yield row_number, hidden, cells
                element.clear()
                if sheet_data is not None:
                    sheet_data.remove(element)  # keep the parsed tree from growing with the sheet
            elif tag == f"{MAIN}mergeCell":
                self.merges += 1

    # --- sheet reads -----------------------------------------------------------------------------------

    def measure(self, part: SheetPart) -> SheetExtent:
        max_row = max_col = elements = 0
        for row, _, cells in self._rows(part, values=False):
            if cells:
                max_row = row
                max_col = max(max_col, cells[-1][0])
                elements += len(cells)
        return SheetExtent(max_row, max_col, elements, self.merges)

    def scan_data_sheet(self, part: SheetPart, observe: Callable[[list[dict]], Callable[[int, dict], None]]
                        | None = None) -> DataSheet:
        """Check and measure a uniform data sheet. `observe(headers)` returns the function called with
        (column index from 0, cell record) for every data cell, for column statistics."""
        header: dict[int, dict] | None = None
        header_row = left = right = last_row = count = hidden_count = 0
        add: Callable[[int, dict], None] = lambda _index, _cell: None
        sample: list[tuple[int, dict[int, dict]]] = []
        for row, hidden, cells in self._rows(part):
            filled = {col: cell for col, cell in cells if cell is not None and _has_value(cell)}
            if not filled:
                continue
            if header is None:
                header, header_row = filled, row
                left, right = min(filled), max(filled)
                if any(col not in filled or filled[col]["value_type"] != "string"
                       or not str(filled[col]["value"]).strip() for col in range(left, right + 1)):
                    raise NotUniform("첫 행이 모든 열에 글자 머리글을 가진 한 줄 머리글이 아닙니다")
                if observe is not None:
                    add = observe([filled[col] for col in range(left, right + 1)])
                continue
            if min(filled) < left or max(filled) > right:
                raise NotUniform(f"{row}행에 머리글 밖 열의 값이 있습니다")
            for col, cell in filled.items():
                add(col - left, cell)
            count += 1
            hidden_count += hidden
            last_row = row
            if len(sample) < SAMPLE_ROWS:
                sample.append((row, filled))
        if header is None or count == 0:
            raise NotUniform("머리글 다음에 데이터 행이 없습니다")
        if self.merges:
            raise NotUniform("병합 셀이 있습니다")
        return DataSheet(part.name, part.target, header_row, left, right, last_row, count, hidden_count,
                         [header[col] for col in range(left, right + 1)], sample)

    def iter_data_rows(self, sheet: DataSheet) -> Iterator[tuple[int, bool, dict[int, dict]]]:
        """(sheet row, hidden, column → cell record) of each data row of a scanned sheet, in sheet order."""
        part = next(item for item in self.sheets if item.target == sheet.target)
        for row, hidden, cells in self._rows(part):
            if row <= sheet.header_row:
                continue
            filled = {col: cell for col, cell in cells if cell is not None and _has_value(cell)}
            if filled:
                yield row, hidden, filled


def _has_value(cell: dict) -> bool:
    return cell["formula"] or (cell["value"] is not None and cell["value"] != "")


def data_sheet_to_json(sheet: DataSheet) -> dict:
    """The scan without its sample (the stored part needed to load the rows later)."""
    return {"name": sheet.name, "target": sheet.target, "header_row": sheet.header_row, "left": sheet.left,
            "right": sheet.right, "last_row": sheet.last_row, "row_count": sheet.row_count,
            "hidden_count": sheet.hidden_count, "headers": sheet.headers}


def data_sheet_from_json(data: dict) -> DataSheet:
    return DataSheet(data["name"], data["target"], data["header_row"], data["left"], data["right"],
                     data["last_row"], data["row_count"], data["hidden_count"], data["headers"], [])


# --- a package without some sheets ---------------------------------------------------------------------------

_CONTENT_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"


def _rewrite(data: bytes, change: Callable[[ElementTree.Element], None]) -> bytes:
    """Parse, change and serialize one small part, keeping its namespace prefixes (markup-compatibility lists
    such as `mc:Ignorable` name prefixes)."""
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("원본 구조 파일에 지원하지 않는 선언이 있습니다")
    for _, (prefix, uri) in ElementTree.iterparse(io.BytesIO(data), events=("start-ns",)):
        ElementTree.register_namespace(prefix, uri)
    root = ElementTree.fromstring(data)
    change(root)
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


def write_without_sheets(path, remove: set[str], out) -> None:
    """Copy the package at `path` to `out` without the worksheets whose part names are in `remove`: their
    `<sheet>` entries, relationships, content-type overrides and parts, the defined names that refer to them
    (sheet-local indexes renumbered) and the calculation chain (it lists cells by sheet id). Other parts stay
    as they are, so the remaining sheets read as in the original."""
    with ZipFile(path) as source:
        root = _xml(source, "xl/workbook.xml")
        relations = _relationships(source, "xl/_rels/workbook.xml.rels", "xl")
        sheets = root.findall(f"{MAIN}sheets/{MAIN}sheet")
        removed_ids = {node.get(REL) for node in sheets if relations.get(node.get(REL)) in remove}
        removed_indexes = [index for index, node in enumerate(sheets) if node.get(REL) in removed_ids]
        removed_names = [node.get("name", "") for node in sheets if node.get(REL) in removed_ids]
        dropped = set(remove) | {"xl/calcChain.xml"}
        dropped |= {posixpath_rels(name) for name in remove}

        def workbook_change(node):
            listing = node.find(f"{MAIN}sheets")
            for sheet in list(listing):
                if sheet.get(REL) in removed_ids:
                    listing.remove(sheet)
            names = node.find(f"{MAIN}definedNames")
            for name in list(names) if names is not None else ():
                local = name.get("localSheetId")
                text = name.text or ""
                if (local is not None and local.isdigit() and int(local) in removed_indexes) or any(
                        f"{sheet}!" in text or f"'{sheet}'!" in text for sheet in removed_names):
                    names.remove(name)
                elif local is not None and local.isdigit():
                    name.set("localSheetId", str(int(local) - sum(index < int(local) for index in removed_indexes)))
            for view in node.iter(f"{MAIN}workbookView"):
                view.attrib.pop("activeTab", None)
                view.attrib.pop("firstSheet", None)

        def relations_change(node):
            for rel in list(node):
                if rel.get("Id") in removed_ids or rel.get("Target", "").endswith("calcChain.xml"):
                    node.remove(rel)

        def types_change(node):
            for override in list(node.findall(f"{_CONTENT_TYPES}Override")):
                if override.get("PartName", "").lstrip("/") in dropped:
                    node.remove(override)

        with ZipFile(out, "w", compression=ZIP_DEFLATED) as target:
            for info in source.infolist():
                if info.filename in dropped:
                    continue
                data = source.read(info)
                if info.filename == "xl/workbook.xml":
                    data = _rewrite(data, workbook_change)
                elif info.filename == "xl/_rels/workbook.xml.rels":
                    data = _rewrite(data, relations_change)
                elif info.filename == "[Content_Types].xml":
                    data = _rewrite(data, types_change)
                target.writestr(info, data)


def posixpath_rels(part: str) -> str:
    folder, _, name = part.rpartition("/")
    return f"{folder}/_rels/{name}.rels"
