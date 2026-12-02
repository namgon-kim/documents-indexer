"""Content read locally from the source, without any model (contract 3.6 `native_extraction`, 3.13 판별용 내용).

- DOCX/PPTX/XLSX/HWP/HWPX: the PoC `NativeExtractor` in `native_text` mode (no image analysis, no XLSX structure
  model). The same elements are the first-pass model input, so `extract` reuses them (I-03 구현 결정).
- TXT/Markdown: paragraphs split at blank lines; Markdown `#` headings become headings.
- PDF: the text layer per page (`pypdf`), for the security assessment, and the pages drawing images
  (`notes.image_pages`: their images are not assessed); the model comes from the layout route, or from this text
  layer when no parser can be used (`extract`, contract 1.10 rule 4).
- PNG/JPEG: nothing is read locally.
Elements have the shape of the parsing adapters' `ParseResult.elements`, the input of `parser_output`.
"""
import re
import zipfile
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from indexer.contract.documents import DocumentFormat
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import FailureReason, UserAction
from indexer.contracts import IndexerError
from indexer.ingestion.failures import DocumentFailed
from indexer.ingestion.formats import NATIVE_FORMATS, PLAIN_TEXT_FORMATS
from indexer.parsing.native_documents import NativeExtractor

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
        if heading and "\n" not in block:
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


def read_local(path: Path, document_format: DocumentFormat) -> LocalContent:
    if document_format in NATIVE_FORMATS:
        return _native(path, document_format)
    if document_format in PLAIN_TEXT_FORMATS:
        return _plain(path, document_format)
    if document_format == DocumentFormat.PDF:
        return _pdf_text_layer(path)
    return LocalContent("none", [], False)
