"""CSV and TSV files as one table, read as a stream (issue #56; design table-datasets: every table is a dataset).

What is decided from the file, never from its extension alone:
- the encoding (`ingestion.text_encoding`), from the first bytes; a part of the file that does not decode under it
  stops the reading (`UndetectableEncoding`), nothing is replaced;
- the delimiter: a comma, a tab, a semicolon or a pipe — the one under which the records of the file have the same
  number of fields most consistently (quoted fields, doubled quotes and line breaks inside quotes are the CSV
  rules of `csv`); the extension's own delimiter wins a tie;
- the header row: the first row when it reads as one — every field a distinct, non-empty text that is not a
  value (a number, a date); otherwise there is none and the table analysis reads the table as it is.

A row with fewer fields than the table's widest is padded with empty fields (a CSV omits trailing empty fields);
the count of such rows is reported, as an uneven file is something to know about.

A table too large for direct extraction (`office_inspection.NATIVE_SHEET_LIMITS`, as an XLSX sheet) is scanned as
a stream like a streamed sheet (`xlsx_stream`): it must be a uniform data table (a header row, every row of the
header's width) and then yields a `DataSheet` (with `source = csv`) and the data rows as cell records of the
sheet's own shape, whose values are read from their shown text (`tables.sources.SOURCE_TEXT`).

Rows and columns count from 1 as in a sheet: the cell of row 3, column 2 is `B3`, whatever the delimiter.
"""
import csv
import io
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from openpyxl.utils import get_column_letter

from indexer.ingestion.text_encoding import TextEncoding, UndetectableEncoding, detect_encoding
from indexer.parsing.xlsx_stream import SAMPLE_ROWS, DataSheet, NotUniform
from indexer.tables.sources import SOURCE_TEXT
from indexer.tables.values import parse_text

PROBE_BYTES = 1024 * 1024
DIALECT_RECORDS = 200  # records read to tell the delimiter
CANDIDATES = (",", "\t", ";", "|")
csv.field_size_limit(10 * 1024 * 1024)


@dataclass(frozen=True)
class Measure:
    rows: int
    columns: int
    uneven_rows: int  # rows whose field count differs from the widest


def _fields(text: str, delimiter: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=False))


def detect_delimiter(text: str, nominal: str) -> str:
    """The delimiter under which the records of `text` have the same number of fields most consistently."""
    best, best_score = nominal, (0.0, 0)
    for delimiter in (nominal, *(item for item in CANDIDATES if item != nominal)):
        try:
            records = _fields(text, delimiter)[:DIALECT_RECORDS]
        except csv.Error:
            continue
        records = [record for record in records if record]
        if not records:
            continue
        counts = Counter(len(record) for record in records)
        width, rows = counts.most_common(1)[0]
        if width < 2:
            continue
        score = (rows / len(records), width)
        if score > best_score:
            best, best_score = delimiter, score
    return best


def _is_value(text: str) -> bool:
    return parse_text(text).kind not in ("text",)


def looks_like_header(first: list[str]) -> bool:
    """The first record is a header: every field a distinct, non-empty text that is not a value (a number, a date,
    a yes/no). A table of text only takes its first row for the header too; the table analysis reads the table
    without a header (as it does for any table) when this is not true."""
    if not first or any(not cell.strip() or _is_value(cell) for cell in first):
        return False
    return len({cell.strip() for cell in first}) == len(first)


class DelimitedFile:
    """One CSV or TSV file: encoding and delimiter are told from its first bytes."""

    def __init__(self, path: Path, nominal_delimiter: str):
        self.path = path
        with path.open("rb") as stream:
            probe = stream.read(PROBE_BYTES + 1)
        self.encoding: TextEncoding = detect_encoding(probe[:PROBE_BYTES], complete=len(probe) <= PROBE_BYTES)
        sample = probe[:PROBE_BYTES]
        self.delimiter = detect_delimiter(self._sample_text(sample), nominal_delimiter)

    def _sample_text(self, sample: bytes) -> str:
        """The decoded probe, up to the last complete line (a probe may end inside a character or a record)."""
        for cut in range(len(sample), max(len(sample) - 8, self.encoding.bom), -1):
            try:
                text = self.encoding.decode(sample[:cut])
            except UnicodeDecodeError:
                continue
            return text.rsplit("\n", 1)[0] if "\n" in text and len(sample) >= PROBE_BYTES else text
        raise UndetectableEncoding("파일의 앞부분을 읽을 수 없습니다. 파일을 UTF-8로 저장해 다시 올려 주세요.")

    def records(self) -> Iterator[list[str]]:
        """Every record, in order; a part that does not decode under the detected encoding ends the read with
        `UndetectableEncoding`. Records are lists of fields as written (a field keeps its spaces)."""
        with self.path.open("rb") as raw:
            raw.seek(self.encoding.bom)
            text = io.TextIOWrapper(raw, encoding=self.encoding.codec, errors="strict", newline="")
            reader = csv.reader(text, delimiter=self.delimiter, strict=False)
            try:
                yield from reader
            except UnicodeDecodeError as error:
                raise UndetectableEncoding(
                    f"파일의 일부를 {self.encoding.label} 텍스트로 읽을 수 없습니다. 파일을 UTF-8로 저장해 다시 올려 주세요."
                ) from error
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
    `WorkbookStream.scan_data_sheet`: the first record is a header of distinct texts, every later record has the
    header's width."""
    header: list[dict] | None = None
    header_row = count = last_row = 0
    sample: list[tuple[int, dict[int, dict]]] = []
    add: Callable[[int, dict], None] = lambda _index, _cell: None
    for row, fields in file.rows():
        if header is None:
            if not looks_like_header(fields):
                raise NotUniform("첫 행이 모든 열에 서로 다른 글자 머리글을 가진 한 줄 머리글이 아닙니다")
            header, header_row = [cell_record(row, column, text) for column, text in enumerate(fields, 1)], row
            if observe is not None:
                add = observe(header)
            continue
        if len(fields) != len(header):
            raise NotUniform(f"{row}행의 열 수({len(fields)})가 머리글({len(header)})과 다릅니다")
        cells = {column: cell_record(row, column, text) for column, text in enumerate(fields, 1) if text.strip()}
        for column, cell in cells.items():
            add(column - 1, cell)
        count += 1
        last_row = row
        if len(sample) < SAMPLE_ROWS:
            sample.append((row, cells))
    if header is None or count == 0:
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
