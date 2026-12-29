"""Content read locally from the source, without any model (contract 3.6 `native_extraction`, 3.13 판별용 내용).

- DOCX/PPTX/XLSX/HWP/HWPX: the PoC `NativeExtractor` in `native_text` mode (no image analysis, no XLSX structure
  model). The same elements are the first-pass model input, so `extract` reuses them (I-03 구현 결정); the pictures
  they place are read for their text by `extract` (`routes.native_images`, `routes.layout`).
- XLSX sheets beyond the direct-extraction limits (`office_inspection.SheetLimits`; design T4 "대용량") are not
  given to `NativeExtractor`: a uniform data sheet is read as a stream (`parsing.xlsx_stream`) into a heading,
  and a table element that holds the header and a sample of rows with the scan in `_xlsx_region.stream`; its rows
  are loaded into a dataset by `extract` straight from the source. The sample is what the upload assessment
  reads, so the sheet stays an unconfirmed range (`notes.partial_sheets`, 3.13 판별 범위). The other sheets go to
  `NativeExtractor` (on a copy of the package without the streamed sheets). A large sheet that is not a uniform
  data sheet fails the document as `extraction_limit_exceeded`, naming why.
- TXT/Markdown: paragraphs split at blank lines; Markdown `#` headings become headings. The text is read in the
  encoding detected from its bytes (`parsing.text_encoding`: UTF-8, UTF-8 BOM, UTF-16, CP949/EUC-KR; the whole file is checked), recorded in
  `notes.source_encoding` with its basis; the source file is not changed.
- CSV/TSV: one table (`parsing.delimited`: encoding, delimiter and header row told from the file). A table within
  the direct-extraction limits is one table element of all its cells; a larger one is read as a stream like a
  streamed XLSX sheet: a table element that holds the header and a sample of rows with the scan in
  `_xlsx_region.stream` (`format = csv`), its rows loaded into a dataset by `extract` from the source, and the
  rest unconfirmed by the upload assessment (`notes.partial_whole_file`). Its location is a range of the file's
  rows and columns (`csv_range`, as A1 ranges count).
- PDF: the text layer and the images each page draws, in drawing order, with the placement notes of each
  page (`routes.pdf_pages`). The security assessment reads the text; the pages holding images
  (`notes.image_pages`) stay unassessed. `extract` sends the pages to a parser and each drawn image alone for OCR
  (`routes.layout`); a page the parser could not read keeps this text layer.
- PNG/JPEG: nothing is read locally.
Elements have the shape of the parsing adapters' `ParseResult.elements`, the input of `parser_output`.
"""
import logging
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from openpyxl.utils import get_column_letter

from indexer.contract.documents import DocumentFormat
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import FailureReason, UserAction
from indexer.contracts import IndexerError
from indexer.ingestion.failures import DocumentFailed
from indexer.ingestion.formats import NATIVE_FORMATS, PLAIN_TEXT_FORMATS, TABULAR_TEXT_FORMATS, TEXT_FORMATS
from indexer.ingestion.routes.pdf_pages import read_pdf
from indexer.parsing.native_documents import (
    UNCONVERTED_CHART_WARNING,
    NativeExtractor,
    sheet_chart,
    unconverted,
)
from indexer.parsing.text_encoding import UndetectableEncoding, read_text
from indexer.parsing.xlsx_pictures import sheet_charts, sheet_pictures, sheet_unread

LOG = logging.getLogger("indexer.ingestion.local")
LOCAL_CONTENT_VERSION = "11"  # part of the stored key: content of another version is read again
_MARKDOWN_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


@dataclass(frozen=True)
class LocalContent:
    provider: str
    elements: list[dict[str, Any]]
    model_input: bool  # the first-pass model is built from these elements
    notes: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"version": LOCAL_CONTENT_VERSION, "provider": self.provider, "elements": self.elements,
                "model_input": self.model_input, "notes": self.notes}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "LocalContent":
        return cls(data["provider"], data["elements"], data["model_input"], data.get("notes", {}))


def _native(path: Path, document_format: DocumentFormat) -> LocalContent:
    try:
        result = NativeExtractor().extract(path, document_format.value)
    except IndexerError as error:
        if error.code == "NATIVE_EXTRACTION_EMPTY":
            return LocalContent(f"native_{document_format.value}", [], True)
        limited = error.code.endswith("_LIMIT")  # NATIVE_TABLE_LIMIT, ARCHIVE_LIMIT, ...
        raise DocumentFailed(
            FailureReason.EXTRACTION_LIMIT_EXCEEDED if limited else FailureReason.CORRUPTED,
            make_error(error.code, error.message,
                       category=ErrorCategory.LIMIT_EXCEEDED if limited else ErrorCategory.INVALID_REQUEST),
            UserAction.CONVERT_FORMAT) from error
    notes = {key: result.raw[key] for key in ("warnings", "limitations", "unlocated_attachments") if key in result.raw}
    notes["absent_kinds"] = absent_kinds(path, document_format)
    return LocalContent(result.provider, list(result.elements), True, notes)


# Evidence kinds a source cannot hold when its file has none of the parts that carry them (contract 3.5: `no` only
# when the possibility is excluded — here by the file's own structure, never because nothing was detected).
_NON_TEXT_KINDS = ["attachment_content", "chart_value", "diagram_connection", "form_value", "image_content",
                   "image_text"]
_OOXML = {DocumentFormat.DOCX: "word/", DocumentFormat.XLSX: "xl/", DocumentFormat.PPTX: "ppt/"}
_DOCX_FORMS = ("<w:sdt", "<w:ffData", "<w14:checkbox")
_DOCX_DRAWINGS = ("<w:drawing", "<w:pict", "<w:object", "<v:")


def absent_kinds(path: Path, document_format: DocumentFormat) -> list[str]:
    """The evidence kinds the file structurally cannot contain (sorted values of `EvidenceKind`).

    - plain text, Markdown, CSV and TSV: no images, charts, diagrams, form fields or embedded files;
    - OOXML packages: images and their text need a media or embedded part, charts a chart part, embedded files an
      embedding part, diagrams a diagram or drawing part (or drawing markup in the Word body), form values a form
      control (Word content controls or legacy fields, Excel/PowerPoint controls). A kind whose parts exist stays
      undecided (`unknown`), and every other format is not judged here."""
    if document_format in TEXT_FORMATS:
        return list(_NON_TEXT_KINDS)
    root = _OOXML.get(document_format)
    if root is None:
        return []
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            body = "".join(archive.read(name).decode("utf-8", "ignore") for name in names
                           if document_format == DocumentFormat.DOCX and name.startswith("word/")
                           and name.endswith(".xml"))
    except (zipfile.BadZipFile, OSError):
        return []
    has = {part: any(f"/{part}/" in f"/{name}" for name in names)
           for part in ("media", "embeddings", "charts", "diagrams", "drawings", "ctrlProps", "activeX")}
    absent = []
    if not has["embeddings"]:
        absent.append("attachment_content")
    if not has["charts"]:
        absent.append("chart_value")
    drawn = has["diagrams"] or has["drawings"] or any(mark in body for mark in _DOCX_DRAWINGS)
    if not drawn and document_format != DocumentFormat.PPTX:  # slides draw shapes as a rule
        absent.append("diagram_connection")
    forms = has["ctrlProps"] or has["activeX"] or any(mark in body for mark in _DOCX_FORMS)
    if not forms:
        absent.append("form_value")
    if not has["media"] and not has["embeddings"]:
        absent += ["image_content", "image_text"]
    return sorted(absent)


def _encoding_failure(error: UndetectableEncoding) -> DocumentFailed:
    """A text whose encoding is not certain is not stored as garbled letters: the document fails, with why and
    what to do (the upload refuses what its first bytes show; this is what only the whole file shows)."""
    return DocumentFailed(FailureReason.UNSUPPORTED_FORMAT,
                          make_error("INVALID_FORMAT", error.reason, category=ErrorCategory.INVALID_REQUEST),
                          UserAction.CONVERT_FORMAT)


_DETECTED_ENCODING = ("인코딩을 자동 감지해 {label}로 읽었습니다(감지는 근거일 뿐 확정이 아닙니다). 글자가 깨져 보이면 인코딩을 "
                      "지정해 다시 처리하거나 파일을 UTF-8로 저장해 다시 올려 주세요.")


def _applied(notes: dict[str, Any], **values: dict[str, Any]) -> None:
    """What was applied, and by what it was decided (`ingestion.source_reading`): kept with the content read."""
    notes.setdefault("source_reading", {}).update(values)


def _encoding_notes(notes: dict[str, Any], encoding) -> None:
    """The encoding the bytes were read as and its basis; a reading that is a detection, not a fact or a declaration,
    is said to be one."""
    _applied(notes, text_encoding={"value": encoding.label, "basis": encoding.basis})
    if encoding.detected:
        notes.setdefault("limitations", []).append(_DETECTED_ENCODING.format(label=encoding.label))


def _plain(path: Path, document_format: DocumentFormat, reading=None) -> LocalContent:
    try:
        text, encoding = read_text(path.read_bytes(), reading.text_encoding if reading else None)
    except UndetectableEncoding as error:
        raise _encoding_failure(error) from error
    text = text.replace("\r\n", "\n")
    elements = []
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        heading = _MARKDOWN_HEADING.match(block) if document_format == DocumentFormat.MARKDOWN else None
        table = markdown_table(block) if document_format == DocumentFormat.MARKDOWN else None
        if table is not None:
            elements.append({"category": "table", "content": {"text": block, "html": table},
                             "_origin": "native_extraction"})
        elif heading and "\n" not in block:
            level, title = len(heading.group(1)), heading.group(2)
            elements.append({"category": "heading", "content": {"text": title,
                                                                 "html": f"<h{level}>{escape(title)}</h{level}>"},
                             "_origin": "native_extraction"})
        else:
            elements.append({"category": "paragraph", "content": {"text": block, "html": ""},
                             "_origin": "native_extraction"})
    notes: dict[str, Any] = {"absent_kinds": absent_kinds(path, document_format)}
    _encoding_notes(notes, encoding)
    return LocalContent(f"plain_{document_format.value}", elements, True, notes)


def _pdf(path: Path) -> LocalContent:
    """The text layer and the drawn images of each page, in drawing order (`routes.pdf_pages`)."""
    elements, notes = read_pdf(path)
    return LocalContent("pdf_text_layer", elements, False, notes)


def _limit_failure(code: str, message: str) -> DocumentFailed:
    return DocumentFailed(FailureReason.EXTRACTION_LIMIT_EXCEEDED,
                          make_error(code, message, category=ErrorCategory.LIMIT_EXCEEDED), UserAction.CONVERT_FORMAT)


def streamed_sheets(book) -> list:
    """The sheet parts beyond the direct-extraction limits (measured as a stream; a part over the XML size bound
    is not parsed for that)."""
    from indexer.office_inspection import MAX_XML_BYTES
    from indexer.office_inspection import NATIVE_SHEET_LIMITS as limits

    large, measured = [], []
    for part in book.sheets:
        if part.size > MAX_XML_BYTES:
            large.append(part)
            continue
        extent = book.measure(part)
        if (limits.exceeds(extent.max_row, extent.max_col) or extent.cell_elements > limits.cell_elements
                or extent.merges > limits.merges):
            large.append(part)
        else:
            measured.append((extent.cell_elements, part))
    total = sum(count for count, _ in measured)
    for count, part in sorted(measured, key=lambda item: -item[0]):  # the workbook-wide bound, largest first
        if total <= limits.workbook_cell_elements:
            break
        large.append(part)
        total -= count
    return large


_DELIMITER_UNDETERMINED = ("구분자를 확정할 수 없습니다: 확장자의 구분자가 모든 레코드를 나누지 않고 다른 구분자로 나뉘는 레코드가 "
                           "있어, 어느 쪽이 파일의 구분자인지 파일만으로는 알 수 없습니다. 잘못된 열 구조로 게시하지 않습니다. "
                           "구분자를 지정해 다시 처리하거나 파일을 쉼표(CSV) 또는 탭(TSV) 구분 형식으로 저장해 다시 올려 주세요.")


_PARTIAL_LIMITATION = ("직접 추출 한도를 넘는 데이터 표는 데이터셋으로 적재했습니다. 업로드 보안 판별은 머리글과 앞부분 "
                       "표본 행으로 했고, 나머지 행은 판별하지 않은 범위로 남습니다.")


def _sheet_elements(sheet, profiles, kind: str = "xlsx_range") -> list[dict[str, Any]]:
    """Heading and table element of a streamed sheet: the table holds the header row and the sample rows. A
    delimited file (`kind` `csv_range`) has no sheet: its table element alone."""
    from indexer.ingestion.datasets import stream_region

    columns = range(sheet.left, sheet.right + 1)
    header = "".join(f'<th scope="col" style="white-space: pre-wrap">{escape(cell["display_text"])}</th>'
                     for cell in sheet.headers)
    head_row = f"<tr>{header}</tr>" if sheet.headers else ""  # a delimited file has no header row
    body = "".join("<tr>" + "".join(f'<td style="white-space: pre-wrap">{escape(cells[col]["display_text"])}</td>'
                                    if col in cells else "<td></td>" for col in columns) + "</tr>"
                   for _, cells in sheet.sample)
    text = "\n".join([cell["display_text"] for cell in sheet.headers]
                      + [cells[col]["display_text"] for _, cells in sheet.sample for col in columns if col in cells])
    location = {"kind": kind, "sheet": sheet.name, "start": sheet.start, "end": sheet.end}
    table = {"page": None, "category": "table", "content": {"text": text, "html": f"<table>{head_row}{body}</table>"},
             "source_location": location, "_origin": "native_extraction", "_container": None,
             "_layout": {"space": "xlsx_region", "row_offset": max(sheet.header_row, 1) - 1, "column_offset": sheet.left - 1,
                         "boundary_origin": "uniform", "boundary_status": "verified"},
             "_xlsx_region": stream_region(sheet, profiles)}
    if kind == "csv_range":
        return [table]
    return [
        {"page": None, "category": "heading", "content": {"text": sheet.name, "html": f"<h1>{escape(sheet.name)}</h1>"},
         "source_location": None, "_origin": "native_extraction", "_layout": None, "_container": None,
         "_xlsx_sheet": sheet.name, "_structural": True},
        table]


def _streamed_picture(picture, index: int) -> dict[str, Any]:
    """The picture element of a streamed sheet's drawing: the shape of the extractor's (`NativeExtractor`), identified
    by the digest of its payload, placed at the cell it is anchored at."""
    return {"id": f"image-{index}", "page": None, "category": "image", "content": {"text": "", "html": ""},
            "source_location": {"kind": "xlsx_cell", "sheet": picture.sheet, "cell": picture.cell},  # the sheet
            # is known whatever is known of the anchor (a picture may be placed by position alone)
            "_origin": "native_image", "_asset_id": picture.digest, "_visual_id": f"image-{index}",
            "_image_format": picture.suffix, "_layout": None, "_container": None,
            "_image_bytes": picture.size, "_source_ref": f"sha256:{picture.digest}"}


def _xlsx(path: Path) -> LocalContent:
    """XLSX: direct extraction, with the sheets beyond its limits read as streams (module doc)."""
    from indexer.ingestion.datasets import profiler
    from indexer.parsing.xlsx_stream import NotUniform, WorkbookStream, write_without_sheets

    try:
        with WorkbookStream(path) as book:
            large = streamed_sheets(book)
            if not large:
                return _native(path, DocumentFormat.XLSX)
            order = [part.name for part in book.sheets]
            with zipfile.ZipFile(path) as archive:  # what a sheet draws is no matter of how its cells are read
                drawn = {part.name: sheet_pictures(archive, part.name, part.target) for part in large}
                charts = {part.name: sheet_charts(archive, part.target) for part in large}
                others = {part.name: sheet_unread(archive, part.target) for part in large}
            streamed: dict[str, list[dict[str, Any]]] = {}
            for part in large:
                ordinal = order.index(part.name) + 1
                LOG.info("xlsx sheet %s is beyond the direct-extraction limits (%s bytes); reading it as a stream",
                         ordinal, part.size)
                profiles: list = []
                try:
                    sheet = book.scan_data_sheet(part, profiler(profiles))
                except NotUniform as error:
                    raise _limit_failure("NATIVE_TABLE_LIMIT", f"{ordinal}번째 시트가 직접 추출 한도를 넘고, 데이터셋으로 "
                                         f"바로 적재할 수 있는 데이터 시트가 아닙니다: {error}") from error
                LOG.info("xlsx sheet %s scanned: %s data rows x %s columns", ordinal, sheet.row_count,
                         len(sheet.headers))
                streamed[part.name] = _sheet_elements(sheet, profiles)
            rest = [name for name in order if name not in streamed]
            native_groups: dict[str, list[dict[str, Any]]] = {}
            notes: dict[str, Any] = {}
            if rest:
                with tempfile.TemporaryDirectory() as folder:
                    copy = Path(folder) / "rest.xlsx"
                    write_without_sheets(path, {part.target for part in large}, copy)
                    native = _native(copy, DocumentFormat.XLSX)
                notes = {key: value for key, value in native.notes.items() if key in ("warnings", "limitations")}
                current = None
                for element in native.elements:
                    current = element.get("_xlsx_sheet", current)
                    native_groups.setdefault(current, []).append(element)
                leading = native_groups.pop(None, [])
            else:
                leading = []
    except DocumentFailed:
        raise
    except (zipfile.BadZipFile, KeyError, ValueError, IndexError, ElementTree.ParseError) as error:
        raise DocumentFailed(FailureReason.CORRUPTED,
                             make_error("INVALID_DOCUMENT", "문서 내부 구조를 확인할 수 없습니다.",
                                        category=ErrorCategory.INVALID_REQUEST),
                             UserAction.CONVERT_FORMAT) from error
    elements = list(leading)
    index = 1 + max((int(str(item["_visual_id"]).removeprefix("image-")) for group in native_groups.values()
                     for item in group if item.get("_origin") == "native_image"), default=-1)
    for name in [*order, *(name for name in native_groups if name not in order)]:  # and the chart sheets
        elements += streamed.get(name) or native_groups.get(name, [])
        elements += [record for chart in charts.get(name, ()) for record in sheet_chart(name, *chart)]
        for cell, item, what in others.get(name, ()):
            location = {"kind": "xlsx_cell", "sheet": name, "cell": cell}
            if item == "picture":  # linked only: a picture nobody can identify or read
                elements.append({"page": None, "category": "image", "content": {"text": "", "html": ""},
                                 "source_location": location, "_origin": "native_image", "_visual_id": f"image-{index}",
                                 "_image_format": "", "_layout": None, "_container": None})
                index += 1
            else:
                place = f"{name}!{cell}" if cell else name
                kind = "diagram_connection" if "SmartArt" in what else "attachment_content"
                elements += unconverted("object", "개체", location, detail=f"{what} ({place})", unread=(kind,))
        for picture in drawn.get(name, ()):  # the pictures of a streamed sheet, after its table
            elements.append(_streamed_picture(picture, index))
            index += 1
    for index, element in enumerate(elements):
        element["id"] = index
    notes["limitations"] = [*notes.get("limitations", []), _PARTIAL_LIMITATION.replace("데이터 표", "데이터 시트")]
    notes["partial_sheets"] = list(streamed)
    if any(charts.values()):
        notes["warnings"] = list(dict.fromkeys([*notes.get("warnings", []), UNCONVERTED_CHART_WARNING]))
    notes["absent_kinds"] = absent_kinds(path, DocumentFormat.XLSX)
    return LocalContent("native_xlsx", elements, True, notes)


def _csv_html(records: list[list[str]], columns: int, header: bool) -> str:
    """The table markup of the records of a delimited file: rows of `columns` cells (a short record is padded
    with empty cells). The first record is marked as the column headers only when it was declared to be the header
    (`SourceReading.header`); otherwise no cell is marked and none is inferred (`parsing.delimited`)."""
    rows = []
    for index, record in enumerate(records):
        tag, scope = ("th", ' scope="col"') if header and index == 0 else ("td", "")
        cells = "".join(f"<{tag}{scope}>{escape(record[column])}</{tag}>" if column < len(record)
                        else f"<{tag}{scope}></{tag}>" for column in range(columns))
        rows.append(f"<tr>{cells}</tr>")
    return f"<table>{''.join(rows)}</table>"


def _delimited(path: Path, document_format: DocumentFormat, reading=None) -> LocalContent:
    """CSV/TSV: one table element (module doc)."""
    from indexer.ingestion.datasets import profiler
    from indexer.office_inspection import MAX_XML_BYTES
    from indexer.office_inspection import NATIVE_SHEET_LIMITS as limits
    from indexer.parsing.delimited import (
        UNDETERMINED,
        DelimitedFile,
        MalformedDelimited,
        scan_data_table,
    )
    from indexer.parsing.xlsx_stream import NotUniform

    nominal = "\t" if document_format == DocumentFormat.TSV else ","
    notes: dict[str, Any] = {"absent_kinds": absent_kinds(path, document_format)}
    try:
        file = DelimitedFile(path, nominal, reading)
        _encoding_notes(notes, file.encoding)
        _applied(notes, delimiter={"value": file.delimiter, "basis": file.delimiter_basis},
                 header={"value": "first_row" if file.header else "none",
                         "basis": "declared" if reading is not None and reading.header else "not_declared"})
        if file.delimiter_basis == UNDETERMINED:  # not read: a table of the wrong columns is not published
            raise DocumentFailed(FailureReason.UNSUPPORTED_FORMAT,
                                 make_error("INVALID_FORMAT", _DELIMITER_UNDETERMINED,
                                            category=ErrorCategory.INVALID_REQUEST), UserAction.CONVERT_FORMAT)
        # beyond the direct-extraction limits by cells, or by bytes (a few huge fields): read as a stream
        oversize = path.stat().st_size > MAX_XML_BYTES
        measure = file.measure(limits.exceeds)
        if oversize or limits.exceeds(measure.rows, measure.columns):
            profiles: list = []
            try:
                sheet = scan_data_table(file, profiler(profiles))
            except NotUniform as error:
                raise _limit_failure("NATIVE_TABLE_LIMIT", "표가 직접 추출 한도를 넘고, 데이터셋으로 바로 적재할 수 있는 "
                                     f"데이터 표가 아닙니다: {error}") from error
            LOG.info("%s table is beyond the direct-extraction limits; read as a stream: %s data rows x %s columns",
                     document_format.value, sheet.row_count, len(sheet.headers))
            element = _sheet_elements(sheet, profiles, kind="csv_range")[-1]
            element["_xlsx_region"]["stream"]["format"] = "csv"
            notes.setdefault("limitations", []).append(_PARTIAL_LIMITATION)
            notes["partial_whole_file"] = True
            elements = [element]
        else:
            records = list(file.records())
            while records and not any(field.strip() for field in records[-1]):
                records.pop()
            if not records:
                return LocalContent(f"native_{document_format.value}", [], True, notes)
            columns = max(len(record) for record in records)
            uneven = sum(len(record) != columns for record in records if any(field.strip() for field in record))
            if uneven:
                notes.setdefault("limitations", []).append(
                    f"열 수가 가장 넓은 행({columns}개)과 다른 행이 {uneven}개 있어 빈 값으로 채웠습니다.")
            end = f"{get_column_letter(columns)}{len(records)}"
            text = "\n".join(" | ".join(record) for record in records)
            elements = [{"page": None, "category": "table",
                         "content": {"text": text, "html": _csv_html(records, columns, file.header)},
                         "source_location": {"kind": "csv_range", "start": "A1", "end": end},
                         "_origin": "native_extraction", "_container": None}]
    except UndetectableEncoding as error:
        raise _encoding_failure(error) from error
    except MalformedDelimited as error:
        raise DocumentFailed(FailureReason.CORRUPTED, make_error("INVALID_DOCUMENT", error.reason,
                                                                 category=ErrorCategory.INVALID_REQUEST),
                             UserAction.CONVERT_FORMAT) from error
    for index, element in enumerate(elements):
        element["id"] = index
    return LocalContent(f"native_{document_format.value}", elements, True, notes)


def read_local(path: Path, document_format: DocumentFormat, reading=None) -> LocalContent:
    """`reading`: the `SourceReading` in force for the document (`ingestion.source_reading.effective`)."""
    if document_format == DocumentFormat.XLSX:
        return _xlsx(path)
    if document_format in TABULAR_TEXT_FORMATS:
        return _delimited(path, document_format, reading)
    if document_format in NATIVE_FORMATS:
        return _native(path, document_format)
    if document_format in PLAIN_TEXT_FORMATS:
        return _plain(path, document_format, reading)
    if document_format == DocumentFormat.PDF:
        return _pdf(path)
    return LocalContent("none", [], False)


_TABLE_RULE = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")


def _pipe_cells(line: str) -> list[str]:
    body = line.strip()
    body = body.removeprefix("|")
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", body)]


def markdown_table(block: str) -> str | None:
    """A Markdown pipe table (a header line, a `---` rule line, then rows) as markup; None for any other block."""
    lines = [line for line in block.split("\n") if line.strip()]
    if len(lines) < 2 or "|" not in lines[0] or not _TABLE_RULE.match(lines[1].strip()):
        return None
    header = _pipe_cells(lines[0])
    if len(_pipe_cells(lines[1])) != len(header) or any("|" not in line for line in lines[2:]):
        return None
    rows = ["<tr>" + "".join(f"<th>{escape(cell)}</th>" for cell in header) + "</tr>"]
    for line in lines[2:]:
        cells = (_pipe_cells(line) + [""] * len(header))[:len(header)]
        rows.append("<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in cells) + "</tr>")
    return "<table>" + "".join(rows) + "</table>"
