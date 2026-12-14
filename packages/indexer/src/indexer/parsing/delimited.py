"""CSV and TSV files as one table, read as a stream (issue #56; design table-datasets: every table is a dataset).

What is told from the file, and what is only a guess — the data is read the same either way, and what is a guess is
recorded as one and never settles the structure of the data:
- the encoding (`parsing.text_encoding`): told from the bytes of the whole file, with its basis; a part that does not
  decode under it stops the reading, nothing is replaced;
- the delimiter: the extension's own (a comma for CSV, a tab for TSV) when the records of the file have a steady
  number of fields under it. Another delimiter (a comma, a tab, a semicolon or a pipe) is taken only when the
  extension's does not split the file into steady records and exactly one other does — a wider table under another
  delimiter is no evidence that it is the right one (a comma file whose fields hold semicolons stays a comma
  file). When several others fit, the extension's stays and the basis says `undetermined`;
- the header row, which is a state of knowledge about the first record (`header_state`): `confirmed` when its fields
  are distinct texts and the rows below hold values (numbers, dates) where it holds names; `denied` when it cannot
  be a header (an empty or repeated field, a value); `uncertain` when it could be either (a table of text only:
  `서울,강남` / `부산,해운대`). Only `confirmed` marks header cells. The first record is a row of data until then:
  nothing is dropped for a header that is not known to be one.

A row with fewer fields than the table's widest is padded with empty fields (a CSV omits trailing empty fields);
the count of such rows is reported, as an uneven file is something to know about.

A table too large for direct extraction (`office_inspection.NATIVE_SHEET_LIMITS`, as an XLSX sheet) is scanned as
a stream like a streamed sheet (`xlsx_stream`): it must be a uniform data table (a confirmed header row, every row of
the header's width) and then yields a `DataSheet` (with `source = csv`) and the data rows as cell records of the
sheet's own shape, whose values are read from their shown text (`tables.sources.SOURCE_TEXT`). A large table whose
header is not confirmed is not loaded: it would need the first record taken for a header, or invented column names,
and a data row lost or a name made up is worse than a refusal that says why.

Rows and columns count from 1 as in a sheet: the cell of row 3, column 2 is `B3`, whatever the delimiter.
"""
import csv
import io
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import chain, islice
from pathlib import Path

from openpyxl.utils import get_column_letter

from indexer.parsing.text_encoding import ACTION, TextEncoding, UndetectableEncoding, detect_file
from indexer.parsing.xlsx_stream import SAMPLE_ROWS, DataSheet, NotUniform
from indexer.tables.sources import SOURCE_TEXT
from indexer.tables.values import parse_text

CANDIDATES = (",", "\t", ";", "|")
csv.field_size_limit(10 * 1024 * 1024)

SAMPLE_CHARS = 1024 * 1024  # of decoded text read to tell the delimiter
DELIMITER_RECORDS = 200  # records of it that are looked at
CONSISTENT = 0.9  # the share of records with the modal number of fields that makes a delimiter steady
HEADER_SAMPLE = 200  # data records read before the header is judged
EXTENSION, STRUCTURE, UNDETERMINED = "extension", "structure", "undetermined"
CONFIRMED, DENIED, UNCERTAIN = "confirmed", "denied", "uncertain"


@dataclass(frozen=True)
class Measure:
    rows: int
    columns: int
    uneven_rows: int  # rows whose field count differs from the widest


def _steady(text: str, delimiter: str) -> bool:
    """The records of `text` split by `delimiter` have the same number of fields (two or more) in nearly all."""
    try:
        records = [record for record in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=False)
                   if record][:DELIMITER_RECORDS]
    except csv.Error:
        return False
    if not records:
        return False
    width, rows = Counter(len(record) for record in records).most_common(1)[0]
    return width >= 2 and rows / len(records) >= CONSISTENT


def detect_delimiter(text: str, nominal: str) -> tuple[str, str]:
    """(delimiter, basis): the extension's own when it splits the records steadily, else the one other that does."""
    if _steady(text, nominal):
        return nominal, EXTENSION
    others = [item for item in CANDIDATES if item != nominal and _steady(text, item)]
    if len(others) == 1:
        return others[0], STRUCTURE
    return nominal, UNDETERMINED if others else EXTENSION


def _kind(text: str) -> str:
    return parse_text(text).kind


def header_state(first: list[str], below: list[list[str]]) -> tuple[str, str]:
    """(state, why) of the first record as a header (module doc). `below`: the records after it."""
    if not first or any(not cell.strip() for cell in first):
        return DENIED, "머리글에 빈 칸이 있습니다"
    if len({cell.strip() for cell in first}) != len(first):
        return DENIED, "머리글에 같은 이름이 있습니다"
    if any(_kind(cell) != "text" for cell in first):
        return DENIED, "첫 행에 숫자·날짜 같은 값이 있습니다"
    for index in range(len(first)):
        column = [row[index] for row in below if index < len(row) and _kind(row[index]) != "empty"]
        if column and 2 * sum(_kind(cell) != "text" for cell in column) >= len(column):
            return CONFIRMED, ""  # the rows below hold values where the first row holds a name
    return UNCERTAIN, "첫 행이 머리글인지 데이터인지 값의 종류로 가려지지 않습니다(모두 글자)"


class DelimitedFile:
    """One CSV or TSV file: its encoding is told from all its bytes, its delimiter from its records."""

    def __init__(self, path: Path, nominal_delimiter: str):
        self.path = path
        self.encoding: TextEncoding = detect_file(path)
        self.delimiter, self.delimiter_basis = detect_delimiter(self._sample(), nominal_delimiter)

    def _sample(self) -> str:
        """The first decoded characters of the file, up to the last complete line."""
        with self.path.open("rb") as raw:
            raw.seek(self.encoding.bom)
            text = io.TextIOWrapper(raw, encoding=self.encoding.codec, errors="strict", newline="").read(SAMPLE_CHARS)
        return text.rsplit("\n", 1)[0] if len(text) >= SAMPLE_CHARS and "\n" in text else text

    def records(self) -> Iterator[list[str]]:
        """Every record, in order. Records are lists of fields as written (a field keeps its spaces). The whole file
        was checked to decode under the encoding, so a failure here is the file changing, or a field over the
        size bound of `csv`, and is reported, never replaced by anything."""
        with self.path.open("rb") as raw:
            raw.seek(self.encoding.bom)
            text = io.TextIOWrapper(raw, encoding=self.encoding.codec, errors="strict", newline="")
            reader = csv.reader(text, delimiter=self.delimiter, strict=False)
            try:
                yield from reader
            except UnicodeDecodeError as error:
                raise UndetectableEncoding(
                    f"파일의 일부를 {self.encoding.label} 텍스트로 읽을 수 없습니다. {ACTION}") from error
            except csv.Error as error:
                raise UndetectableEncoding(f"CSV 구조를 읽을 수 없습니다({error}). 파일을 확인해 다시 올려 주세요.") from error

    def rows(self) -> Iterator[tuple[int, list[str]]]:
        """(row number from 1, fields) of every non-empty record; the numbers count the file's records."""
        for number, record in enumerate(self.records(), 1):
            if any(field.strip() for field in record):
                yield number, record

    def measure(self, limit: Callable[[int, int], bool] | None = None) -> Measure:
        """Rows (records with a value), the widest record and how many differ — one pass, nothing kept. `limit`
        (rows, columns → True when over) stops the pass early: the counts are then lower bounds."""
        rows = columns = 0
        widths: Counter = Counter()
        for _, record in self.rows():
            rows += 1
            columns = max(columns, len(record))
            widths[len(record)] += 1
            if limit is not None and limit(rows, columns):
                break
        return Measure(rows, columns, rows - widths[columns] if widths else 0)


# --- a stream like a streamed sheet ------------------------------------------------------------------------


def cell_record(row: int, column: int, text: str) -> dict:
    """A cell record of the shape the dataset builder reads, valued from its text (`SOURCE_TEXT`)."""
    address = f"{get_column_letter(column)}{row}"
    return {"row": row, "column": column, "address": address, "value": text, "value_type": SOURCE_TEXT,
            "value_category": None, "formula": False, "cache_status": None, "display_text": text, "text": text,
            "hidden_merged": False, "merged_range": None}


def scan_data_table(file: DelimitedFile, observe: Callable[[list[dict]], Callable[[int, dict], None]] | None = None
                    ) -> DataSheet:
    """Check a table as a uniform data table and collect what its dataset needs before any row is loaded, as
    `WorkbookStream.scan_data_sheet`: the first record is a confirmed header (judged on the records below it, so the
    first records are held until then), every later record has the header's width."""
    pending = file.rows()
    first = next(pending, None)
    if first is None:
        raise NotUniform("머리글 다음에 데이터 행이 없습니다")
    held = list(islice(pending, HEADER_SAMPLE))
    state, why = header_state(first[1], [fields for _, fields in held])
    if state != CONFIRMED:
        raise NotUniform(f"{why}. 첫 행을 데이터로 잃거나 머리글을 지어내지 않도록 적재하지 않습니다")
    header_row = first[0]
    header = [cell_record(header_row, column, text) for column, text in enumerate(first[1], 1)]
    add = observe(header) if observe is not None else (lambda _index, _cell: None)
    count = last_row = 0
    sample: list[tuple[int, dict[int, dict]]] = []
    for row, fields in chain(held, pending):
        if len(fields) != len(header):
            raise NotUniform(f"{row}행의 열 수({len(fields)})가 머리글({len(header)})과 다릅니다")
        cells = {column: cell_record(row, column, text) for column, text in enumerate(fields, 1) if text.strip()}
        for column, cell in cells.items():
            add(column - 1, cell)
        count += 1
        last_row = row
        if len(sample) < SAMPLE_ROWS:
            sample.append((row, cells))
    if count == 0:
        raise NotUniform("머리글 다음에 데이터 행이 없습니다")
    return DataSheet(None, "csv", header_row, 1, len(header), last_row, count, 0, header, sample)


def iter_data_rows(file: DelimitedFile, sheet: DataSheet) -> Iterator[tuple[int, bool, dict[int, dict]]]:
    """(row, hidden, column → cell record) of each data row of a scanned table, as `WorkbookStream.iter_data_rows`
    (a delimited file has no hidden rows)."""
    for row, fields in file.rows():
        if row <= sheet.header_row:
            continue
        cells = {column: cell_record(row, column, text) for column, text in enumerate(fields, 1) if text.strip()}
        if cells:
            yield row, False, cells
