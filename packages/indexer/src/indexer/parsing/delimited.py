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
- the header row is **not** told from the content: whether a first record names the columns or is data cannot be
  decided from the values (`서울,미정` / `부산,100` reads either way). The reader marks no header; a table within the
  direct extraction limits goes to the table analysis, which infers a header and records that it did
  (`structure_state = inferred`), and a streamed table is read headerless: columns with technical names
  (`열1`, `열2`...), every record a data row, the structure `unresolved`. Nothing is dropped for a header that is
  not known to be one, and no column name is made up from a guess.

A row with fewer fields than the table's widest is padded with empty fields (a CSV omits trailing empty fields);
the count of such rows is reported, as an uneven file is something to know about.

A table too large for direct extraction (`office_inspection.NATIVE_SHEET_LIMITS`, as an XLSX sheet) is scanned as
a stream like a streamed sheet (`xlsx_stream`): it must be a uniform table (every record the width of the first) and
then yields a `DataSheet` (with `source = csv`, `header_row = 0`: no header row) and the records as cell records of
the sheet's own shape, whose values are read from their shown text (`tables.sources.SOURCE_TEXT`).

Rows and columns count from 1 as in a sheet: the cell of row 3, column 2 is `B3`, whatever the delimiter.
"""
import csv
import io
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from openpyxl.utils import get_column_letter

from indexer.parsing.text_encoding import ACTION, TextEncoding, UndetectableEncoding, detect_file
from indexer.parsing.xlsx_stream import SAMPLE_ROWS, DataSheet, NotUniform
from indexer.tables.sources import SOURCE_TEXT

CANDIDATES = (",", "\t", ";", "|")
csv.field_size_limit(10 * 1024 * 1024)

SAMPLE_CHARS = 1024 * 1024  # of decoded text read to tell the delimiter
DELIMITER_RECORDS = 200  # records of it that are looked at
CONSISTENT = 0.9  # the share of records with the modal number of fields that makes a delimiter steady
EXTENSION, STRUCTURE, UNDETERMINED = "extension", "structure", "undetermined"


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
    """Check a table as a uniform table and collect what its dataset needs before any row is loaded, as
    `WorkbookStream.scan_data_sheet`: every record has the width of the first. There is no header row (module
    doc): the columns are named `열1`, `열2`... and every record is data."""
    width = 0
    count = last_row = 0
    sample: list[tuple[int, dict[int, dict]]] = []
    add: Callable[[int, dict], None] = lambda _index, _cell: None
    for row, fields in file.rows():
        if not width:
            width = len(fields)
            if observe is not None:
                add = observe([cell_record(0, column, f"열{column}") for column in range(1, width + 1)])
        elif len(fields) != width:
            raise NotUniform(f"{row}행의 열 수({len(fields)})가 첫 행({width})과 다릅니다")
        cells = {column: cell_record(row, column, text) for column, text in enumerate(fields, 1) if text.strip()}
        for column, cell in cells.items():
            add(column - 1, cell)
        count += 1
        last_row = row
        if len(sample) < SAMPLE_ROWS:
            sample.append((row, cells))
    if count == 0:
        raise NotUniform("데이터 행이 없습니다")
    return DataSheet(None, "csv", 0, 1, width, last_row, count, 0, [], sample)


def iter_data_rows(file: DelimitedFile, sheet: DataSheet) -> Iterator[tuple[int, bool, dict[int, dict]]]:
    """(row, hidden, column → cell record) of each data row of a scanned table, as `WorkbookStream.iter_data_rows`
    (a delimited file has no hidden rows)."""
    for row, fields in file.rows():
        if row <= sheet.header_row:
            continue
        cells = {column: cell_record(row, column, text) for column, text in enumerate(fields, 1) if text.strip()}
        if cells:
            yield row, False, cells
