"""Source format detection at upload (contract 2.4 `DocumentFormat`, 3.15; group 1 I-06 step 1).

The file name's extension names the claimed format and the content must match it (signature, package marker),
as the PoC upload did (`apps/api/main.py`, `documents.SUPPORTED_FORMATS`). Package formats are checked against
the PoC archive limits (entries, expanded size, encrypted or unsafe member names) before anything opens them.
`PROCESSABLE` is what this ingestion path extracts; other detectable formats are refused at upload with
`INVALID_FORMAT` so nothing is stored for them. Text files (TXT, Markdown, CSV, TSV) must be in an encoding that
`parsing.text_encoding` reads all of (checked on the whole file); TIFF is read page by page as page images.
"""
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from indexer.contract.documents import DocumentFormat
from indexer.ingestion.errors import IngestionError, ingestion_error
from indexer.parsing.text_encoding import UndetectableEncoding, detect_file

MAX_ARCHIVE_ENTRIES = 10_000
MAX_ARCHIVE_EXPANDED_BYTES = 500 * 1024 * 1024

OLE = bytes.fromhex("D0CF11E0A1B11AE1")
_EXTENSIONS: dict[str, DocumentFormat] = {
    ".pdf": DocumentFormat.PDF, ".docx": DocumentFormat.DOCX, ".doc": DocumentFormat.DOC,
    ".hwp": DocumentFormat.HWP, ".hwpx": DocumentFormat.HWPX, ".xlsx": DocumentFormat.XLSX,
    ".xls": DocumentFormat.XLS, ".pptx": DocumentFormat.PPTX, ".ppt": DocumentFormat.PPT,
    ".csv": DocumentFormat.CSV, ".tsv": DocumentFormat.TSV, ".jpg": DocumentFormat.JPEG,
    ".jpeg": DocumentFormat.JPEG, ".png": DocumentFormat.PNG, ".tif": DocumentFormat.TIFF,
    ".tiff": DocumentFormat.TIFF, ".eml": DocumentFormat.EML, ".msg": DocumentFormat.MSG,
    ".html": DocumentFormat.HTML, ".htm": DocumentFormat.HTML, ".md": DocumentFormat.MARKDOWN,
    ".markdown": DocumentFormat.MARKDOWN, ".txt": DocumentFormat.TXT,
}
MEDIA_TYPES: dict[DocumentFormat, str] = {
    DocumentFormat.PDF: "application/pdf",
    DocumentFormat.DOCX: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    DocumentFormat.DOC: "application/msword",
    DocumentFormat.HWP: "application/x-hwp",
    DocumentFormat.HWPX: "application/hwp+zip",
    DocumentFormat.XLSX: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    DocumentFormat.XLS: "application/vnd.ms-excel",
    DocumentFormat.PPTX: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    DocumentFormat.PPT: "application/vnd.ms-powerpoint",
    DocumentFormat.CSV: "text/csv", DocumentFormat.TSV: "text/tab-separated-values",
    DocumentFormat.JPEG: "image/jpeg", DocumentFormat.PNG: "image/png", DocumentFormat.TIFF: "image/tiff",
    DocumentFormat.EML: "message/rfc822", DocumentFormat.MSG: "application/vnd.ms-outlook",
    DocumentFormat.HTML: "text/html", DocumentFormat.MARKDOWN: "text/markdown", DocumentFormat.TXT: "text/plain",
}
PACKAGE_MARKERS = {DocumentFormat.DOCX: "word/document.xml", DocumentFormat.XLSX: "xl/workbook.xml",
                   DocumentFormat.PPTX: "ppt/presentation.xml", DocumentFormat.HWPX: "Contents/content.hpf"}
NATIVE_FORMATS = frozenset({DocumentFormat.DOCX, DocumentFormat.PPTX, DocumentFormat.XLSX, DocumentFormat.HWP,
                            DocumentFormat.HWPX})
PLAIN_TEXT_FORMATS = frozenset({DocumentFormat.TXT, DocumentFormat.MARKDOWN})
TABULAR_TEXT_FORMATS = frozenset({DocumentFormat.CSV, DocumentFormat.TSV})  # one table, read locally
TEXT_FORMATS = PLAIN_TEXT_FORMATS | TABULAR_TEXT_FORMATS  # read with a detected encoding (`text_encoding`)
LOCAL_FORMATS = NATIVE_FORMATS | TEXT_FORMATS  # read from the source file alone, no parser (`routes.local`)
PAGE_IMAGE_FORMATS = frozenset({DocumentFormat.PDF, DocumentFormat.PNG, DocumentFormat.JPEG, DocumentFormat.TIFF})
PROCESSABLE = LOCAL_FORMATS | PAGE_IMAGE_FORMATS


@dataclass(frozen=True)
class DetectedFormat:
    format: DocumentFormat
    media_type: str


def _invalid(message: str) -> IngestionError:
    return IngestionError(ingestion_error("INVALID_FORMAT", message))


def _check_package(path: Path, document_format: DocumentFormat) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if (len(members) > MAX_ARCHIVE_ENTRIES
                    or sum(item.file_size for item in members) > MAX_ARCHIVE_EXPANDED_BYTES):
                raise IngestionError(ingestion_error("ARCHIVE_LIMIT", "압축 해제 크기 또는 파일 개수 제한을 초과했습니다."))
            names = {item.filename for item in members}
            if len(names) != len(members) or any(
                    "\\" in item.filename or PurePosixPath(item.filename).is_absolute()
                    or ".." in PurePosixPath(item.filename).parts for item in members):
                raise _invalid("문서 압축 구조를 확인할 수 없습니다.")
            if any(item.flag_bits & 1 for item in members):
                raise IngestionError(ingestion_error("ENCRYPTED_FILE", "암호가 설정된 문서입니다."))
            if PACKAGE_MARKERS[document_format] not in names:
                raise _invalid("문서 형식을 확인할 수 없습니다.")
    except zipfile.BadZipFile as error:
        raise _invalid("문서 압축 형식이 올바르지 않습니다.") from error


def _check_text(path: Path, reading=None) -> None:
    """The whole file is text in a supported encoding (`parsing.text_encoding`, read as a stream) — the one the
    uploader declared, else the one told from the bytes; otherwise it is refused with what to do, never stored to
    be read as garbled letters."""
    try:
        detect_file(path, reading.text_encoding if reading else None)
    except UndetectableEncoding as error:
        raise _invalid(error.reason) from error


def detect_format(path: Path, file_name: str, reading=None) -> DetectedFormat:
    """`INVALID_FORMAT` for an unknown extension, content that does not match it or a format this path does not
    process; `ARCHIVE_LIMIT`/`ENCRYPTED_FILE` for packages over the limits or encrypted."""
    document_format = _EXTENSIONS.get(PurePosixPath(file_name).suffix.lower())
    if document_format is None:
        raise _invalid("지원하지 않는 문서 형식입니다.")
    with path.open("rb") as stream:
        signature = stream.read(8)
    if not signature:
        raise _invalid("빈 파일입니다.")
    expected = {DocumentFormat.PDF: (b"%PDF-",), DocumentFormat.PNG: (b"\x89PNG\r\n\x1a\n",),
                DocumentFormat.JPEG: (b"\xff\xd8\xff",), DocumentFormat.TIFF: (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"),
                DocumentFormat.HWP: (OLE,), DocumentFormat.DOC: (OLE,), DocumentFormat.XLS: (OLE,),
                DocumentFormat.PPT: (OLE,), DocumentFormat.MSG: (OLE,)}
    if document_format in PACKAGE_MARKERS:
        if not signature.startswith(b"PK\x03\x04"):
            raise _invalid("파일 내용과 확장자가 일치하지 않습니다.")
    elif document_format in expected:
        if not signature.startswith(expected[document_format]):
            raise _invalid("파일 내용과 확장자가 일치하지 않습니다.")
    else:
        _check_text(path, reading)
    if document_format not in PROCESSABLE:
        raise _invalid("이 문서 형식은 아직 처리하지 않습니다. 지원 형식으로 변환해 올려 주세요.")
    if document_format in PACKAGE_MARKERS:
        _check_package(path, document_format)
    return DetectedFormat(document_format, MEDIA_TYPES[document_format])
