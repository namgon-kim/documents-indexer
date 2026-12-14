"""CSV and TSV files as one table, read as a stream (issue #56; design table-datasets: every table is a dataset).

What is declared, what is told from the file, and what is only a guess — the data is read the same either way, and
what is a guess is recorded as one and never settles the structure of the data. A declaration (`SourceReading`,
contract 2.4) is the person's statement and is applied as it is; what is not declared is:
- the encoding (`parsing.text_encoding`): told from the bytes of the whole file, with its basis; a part that does not
  decode under it stops the reading, nothing is replaced;
- the delimiter: the extension's own (a comma for CSV, a tab for TSV) when it splits nearly every record into
  several fields. Another delimiter (a comma, a tab, a semicolon or a pipe) is taken only when the extension's splits
  hardly any record and exactly one other does. How many fields the records have, and whether they all have the same
  number, is no evidence about which delimiter it is: a wider table under another delimiter is not a reason, and an
  uneven file keeps its delimiter (`id;부서;금액` / `1;영업` / `2;개발;200` is a semicolon file with an uneven row —
  that is checked apart, below). When several others fit, the table would have columns nobody can vouch for: the file
  is not read (`undetermined`);
- the header row is **not** told from the content: whether a first record names the columns or is data cannot be
  decided from the values (`서울,미정` / `부산,100` reads either way). Declared `first_row`, the first record's fields
  are the column names (`<th>` cells in a table within the direct extraction limits, header cells in a streamed
  one). Otherwise no header is marked and none is inferred: the table is read with columns of technical names
  (`열1`, `열2`...) and every record is a data row. Nothing is dropped for a header that is not known to be one,
  and no column name is made up from a guess.

The records are read strictly (`csv` strict mode): a quote that is not closed, or text after a closing quote, is
`MalformedDelimited`, never a file whose rest is silently one cell.

A row with fewer fields than the table's widest is padded with empty fields (a CSV omits trailing empty fields);
the count of such rows is reported, as an uneven file is something to know about.

A table too large for direct extraction (`office_inspection.NATIVE_SHEET_LIMITS`, as an XLSX sheet) is scanned as
a stream like a streamed sheet (`xlsx_stream`): it must be a uniform table (every record the width of the first) and
then yields a `DataSheet` (with `source = csv`; `header_row` 0 when there is no declared header row) and the records
as cell records of the sheet's own shape, whose values are read from their shown text
(`tables.sources.SOURCE_TEXT`).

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
EXTENSION, STRUCTURE, UNDETERMINED, DECLARED = "extension", "structure", "undetermined", "declared"


class MalformedDelimited(ValueError):
    """The file is not well-formed CSV: a quote that is not closed or is followed by text, or a field over the
    size bound. `reason` is for the user and never carries content."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Measure:
    rows: int
    columns: int
    uneven_rows: int  # rows whose field count differs from the widest


def _split_share(text: str, delimiter: str) -> float:
    """The share of the records of `text` that `delimiter` splits into several fields."""
    try:
        records = [record for record in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=False)
                   if record][:DELIMITER_RECORDS]
    except csv.Error:
        return 0.0
    return sum(len(record) >= 2 for record in records) / len(records) if records else 0.0


def detect_delimiter(text: str, nominal: str) -> tuple[str, str]:
    """(delimiter, basis), decided by comparing how many records each candidate splits, never by a threshold:
    the extension's own is kept unless another candidate splits strictly more records; that one is taken when it is
    the only one with the most (`structure`, said in the processing record). Several candidates splitting equally
    more than the extension's own is not decided (`undetermined`): the uploader declares it."""
    shares = {item: _split_share(text, item) for item in CANDIDATES}
    shares.setdefault(nominal, _split_share(text, nominal))
    best = max(shares.values())
    if shares[nominal] >= best:
        return nominal, EXTENSION
    leaders = [item for item, share in shares.items() if share == best]
    if len(leaders) == 1:
        return leaders[0], STRUCTURE
    return nominal, UNDETERMINED


class DelimitedFile:
    """One CSV or TSV file: what the uploader declared, else its encoding told from all its bytes and its delimiter
    from its records."""

    def __init__(self, path: Path, nominal_delimiter: str, reading=None):
        """`reading`: the `SourceReading` declared for the document (None: nothing declared)."""
        self.path = path
        self.encoding: TextEncoding = detect_file(path, reading.text_encoding if reading else None)
        if reading is not None and reading.delimiter is not None:
            self.delimiter, self.delimiter_basis = reading.delimiter, DECLARED
        else:
            self.delimiter, self.delimiter_basis = detect_delimiter(self._sample(), nominal_delimiter)
        self.header = reading is not None and reading.header == "first_row"

    def _sample(self) -> str:
        """The first decoded characters of the file, up to the last complete line."""
        with self.path.open("rb") as raw:
            raw.seek(self.encoding.bom)
            text = io.TextIOWrapper(raw, encoding=self.encoding.codec, errors="strict", newline="").read(SAMPLE_CHARS)
        return text.rsplit("\n", 1)[0] if len(text) >= SAMPLE_CHARS and "\n" in text else text

    def records(self) -> Iterator[list[str]]:
        """Every record, in order. Records are lists of fields as written (a field keeps its spaces). The whole file
        was checked to decode under the encoding, so a decoding failure here is the file changing and is reported,
        never replaced by anything; a quote that is not closed is `MalformedDelimited`."""
        with self.path.open("rb") as raw:
            raw.seek(self.encoding.bom)
            text = io.TextIOWrapper(raw, encoding=self.encoding.codec, errors="strict", newline="")
            reader = csv.reader(text, delimiter=self.delimiter, strict=True)
            try:
                yield from reader
            except UnicodeDecodeError as error:
                raise UndetectableEncoding(
                    f"파일의 일부를 {self.encoding.label} 텍스트로 읽을 수 없습니다. {ACTION}") from error
            except csv.Error as error:
                raise MalformedDelimited(
                    f"{reader.line_num}번째 줄 부근에서 인용부호(\")가 닫히지 않았거나 잘못 쓰였습니다({error}). "
                    "파일을 확인해 다시 올려 주세요.") from error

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
    `WorkbookStream.scan_data_sheet`: every record has the width of the first. Declared `first_row`, the first
    record is the header (its fields name the columns); otherwise there is no header row — the columns are named
    `열1`, `열2`... and every record is data (module doc)."""
    header: list[dict] = []
    width = header_row = 0
    count = last_row = 0
    sample: list[tuple[int, dict[int, dict]]] = []
    add: Callable[[int, dict], None] = lambda _index, _cell: None
    for row, fields in file.rows():
        if not width:
            width = len(fields)
            if file.header:
                header, header_row = [cell_record(row, column, text) for column, text in enumerate(fields, 1)], row
            if observe is not None:
                add = observe(header or [cell_record(0, column, f"열{column}") for column in range(1, width + 1)])
            if file.header:
                continue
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
    return DataSheet(None, "csv", header_row, 1, width, last_row, count, 0, header, sample)


def iter_data_rows(file: DelimitedFile, sheet: DataSheet) -> Iterator[tuple[int, bool, dict[int, dict]]]:
    """(row, hidden, column → cell record) of each data row of a scanned table, as `WorkbookStream.iter_data_rows`
    (a delimited file has no hidden rows)."""
    for row, fields in file.rows():
        if row <= sheet.header_row:
            continue
        cells = {column: cell_record(row, column, text) for column, text in enumerate(fields, 1) if text.strip()}
        if cells:
            yield row, False, cells
