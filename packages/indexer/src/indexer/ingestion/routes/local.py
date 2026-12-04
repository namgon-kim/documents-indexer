"""Content read locally from the source, without any model (contract 3.6 `native_extraction`, 3.13 판별용 내용).

- DOCX/PPTX/XLSX/HWP/HWPX: the PoC `NativeExtractor` in `native_text` mode (no image analysis, no XLSX structure
  model). The same elements are the first-pass model input, so `extract` reuses them (I-03 구현 결정).
- XLSX sheets beyond the direct-extraction limits (`office_inspection.SheetLimits`; design T4 "대용량") are not
  given to `NativeExtractor`: a uniform data sheet is read as a stream (`parsing.xlsx_stream`) into a heading,
  and a table element that holds the header and a sample of rows with the scan in `_xlsx_region.stream`; its rows
  are loaded into a dataset by `extract` straight from the source. The sample is what the upload assessment
  reads, so the sheet stays an unconfirmed range (`notes.partial_sheets`, 3.13 판별 범위). The other sheets go to
  `NativeExtractor` (on a copy of the package without the streamed sheets). A large sheet that is not a uniform
  data sheet fails the document as `extraction_limit_exceeded`, naming why.
- TXT/Markdown: paragraphs split at blank lines; Markdown `#` headings become headings.
- PDF: the text layer per page (`pypdf`), for the security assessment, and the pages drawing images
  (`notes.image_pages`: their images are not assessed); the model comes from the layout route, or from this text
  layer when no parser can be used (`extract`, contract 1.10 rule 4).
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

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from indexer.contract.documents import DocumentFormat
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import FailureReason, UserAction
from indexer.contracts import IndexerError
from indexer.ingestion.failures import DocumentFailed
from indexer.ingestion.formats import NATIVE_FORMATS, PLAIN_TEXT_FORMATS
from indexer.parsing.native_documents import NativeExtractor

LOG = logging.getLogger("indexer.ingestion.local")
LOCAL_CONTENT_VERSION = "1"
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
        result = NativeExtractor(None, "native_text").extract(path, document_format.value)
    except IndexerError as error:
        if error.code == "NATIVE_EXTRACTION_EMPTY":
            return LocalContent(f"native_{document_format.value}", [], True)
        limited = error.code.endswith("_LIMIT")  # NATIVE_IMAGE_LIMIT, NATIVE_TABLE_LIMIT, ARCHIVE_LIMIT, ...
        raise DocumentFailed(
            FailureReason.EXTRACTION_LIMIT_EXCEEDED if limited else FailureReason.CORRUPTED,
            make_error(error.code, error.message,
                       category=ErrorCategory.LIMIT_EXCEEDED if limited else ErrorCategory.INVALID_REQUEST),
            UserAction.CONVERT_FORMAT) from error
    notes = {key: result.raw[key] for key in ("warnings", "limitations") if key in result.raw}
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

    - plain text and Markdown: no images, charts, diagrams, form fields or embedded files;
    - OOXML packages: images and their text need a media or embedded part, charts a chart part, embedded files an
      embedding part, diagrams a diagram or drawing part (or drawing markup in the Word body), form values a form
      control (Word content controls or legacy fields, Excel/PowerPoint controls). A kind whose parts exist stays
      undecided (`unknown`), and every other format is not judged here."""
    if document_format in PLAIN_TEXT_FORMATS:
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


def _plain(path: Path, document_format: DocumentFormat) -> LocalContent:
    text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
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
    return LocalContent(f"plain_{document_format.value}", elements, True,
                        {"absent_kinds": absent_kinds(path, document_format)})


def _pdf_text_layer(path: Path) -> LocalContent:
    elements = []
    try:
        with path.open("rb") as stream:
            for number, page in enumerate(PdfReader(stream).pages, 1):
                try:
                    text = (page.extract_text() or "").strip()
                except (PdfReadError, ValueError, KeyError, TypeError):
                    continue  # the page stays unassessed (coverage partial)
                if text:
                    elements.append({"page": number, "category": "paragraph", "content": {"text": text, "html": ""},
                                     "_origin": "pdf_text_layer"})
    except (PdfReadError, OSError, ValueError) as error:
        raise DocumentFailed(FailureReason.CORRUPTED,
                             make_error("INVALID_DOCUMENT", "PDF를 읽을 수 없습니다.",
                                        category=ErrorCategory.INVALID_REQUEST),
                             UserAction.CONVERT_FORMAT) from error
    return LocalContent("pdf_text_layer", elements, False, {"image_pages": sorted(pdf_image_pages(path))})


def pdf_image_pages(path: Path) -> set[int]:
    """Pages that draw image objects (`/XObject` of `/Subtype /Image` in the page resources): their image content
    needs a parser or VLM. Unreadable pages or files give no pages (the text layer read reports those)."""
    pages: set[int] = set()
    try:
        with path.open("rb") as stream:
            for number, page in enumerate(PdfReader(stream).pages, 1):
                try:
                    resources = page.get("/Resources")
                    objects = resources.get_object().get("/XObject") if resources is not None else None
                    if objects is not None and any(item.get_object().get("/Subtype") == "/Image"
                                                   for item in objects.get_object().values()):
                        pages.add(number)
                except (PdfReadError, ValueError, KeyError, TypeError, AttributeError):
                    continue
    except (PdfReadError, OSError, ValueError):
        return set()
    return pages


def _limit_failure(code: str, message: str) -> DocumentFailed:
    return DocumentFailed(FailureReason.EXTRACTION_LIMIT_EXCEEDED,
                          make_error(code, message, category=ErrorCategory.LIMIT_EXCEEDED), UserAction.CONVERT_FORMAT)


def _streamed_sheets(book) -> list:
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


def _sheet_elements(sheet, profiles) -> list[dict[str, Any]]:
    """Heading and table element of a streamed sheet: the table holds the header row and the sample rows."""
    from indexer.ingestion.datasets import stream_region

    columns = range(sheet.left, sheet.right + 1)
    header = "".join(f'<th scope="col" style="white-space: pre-wrap">{escape(cell["display_text"])}</th>'
                     for cell in sheet.headers)
    body = "".join("<tr>" + "".join(f'<td style="white-space: pre-wrap">{escape(cells[col]["display_text"])}</td>'
                                    if col in cells else "<td></td>" for col in columns) + "</tr>"
                   for _, cells in sheet.sample)
    text = "\n".join([cell["display_text"] for cell in sheet.headers]
                      + [cells[col]["display_text"] for _, cells in sheet.sample for col in columns if col in cells])
    location = {"kind": "xlsx_range", "sheet": sheet.name, "start": sheet.start, "end": sheet.end}
    return [
        {"page": None, "category": "heading", "content": {"text": sheet.name, "html": f"<h1>{escape(sheet.name)}</h1>"},
         "source_location": None, "_origin": "native_extraction", "_layout": None, "_container": None,
         "_xlsx_sheet": sheet.name},
        {"page": None, "category": "table", "content": {"text": text, "html": f"<table><tr>{header}</tr>{body}</table>"},
         "source_location": location, "_origin": "native_extraction", "_container": None,
         "_layout": {"space": "xlsx_region", "row_offset": sheet.header_row - 1, "column_offset": sheet.left - 1,
                     "boundary_origin": "uniform", "boundary_status": "verified"},
         "_xlsx_region": stream_region(sheet, profiles)}]


def _xlsx(path: Path) -> LocalContent:
    """XLSX: direct extraction, with the sheets beyond its limits read as streams (module doc)."""
    from indexer.ingestion.datasets import profiler
    from indexer.parsing.xlsx_stream import NotUniform, WorkbookStream, write_without_sheets

    try:
        with WorkbookStream(path) as book:
            large = _streamed_sheets(book)
            if not large:
                return _native(path, DocumentFormat.XLSX)
            order = [part.name for part in book.sheets]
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
    for name in order:
        elements += streamed.get(name) or native_groups.get(name, [])
    for index, element in enumerate(elements):
        element["id"] = index
    limitation = ("직접 추출 한도를 넘는 데이터 시트는 데이터셋으로 적재했습니다. 업로드 보안 판별은 머리글과 앞부분 "
                  "표본 행으로 했고, 나머지 행은 판별하지 않은 범위로 남습니다.")
    notes["limitations"] = [*notes.get("limitations", []), limitation]
    notes["partial_sheets"] = list(streamed)
    notes["absent_kinds"] = absent_kinds(path, DocumentFormat.XLSX)
    return LocalContent("native_xlsx", elements, True, notes)


def read_local(path: Path, document_format: DocumentFormat) -> LocalContent:
    if document_format == DocumentFormat.XLSX:
        return _xlsx(path)
    if document_format in NATIVE_FORMATS:
        return _native(path, document_format)
    if document_format in PLAIN_TEXT_FORMATS:
        return _plain(path, document_format)
    if document_format == DocumentFormat.PDF:
        return _pdf_text_layer(path)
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
