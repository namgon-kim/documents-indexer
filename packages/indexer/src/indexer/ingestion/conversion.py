"""The source as it is read (contract 3.6 `format_conversion`).

A legacy Office original (`formats.READ_AS`) is converted once and read from that derived file by everything that
reads content; the original stays what is stored, hashed and provided. The derived file lies under the document's
prefix (removed with it) and its key names the source and the converter revision, so another converter makes its own.
"""
import tempfile
from io import BytesIO
from pathlib import Path

from indexer.contract.documents import READ_AS, Document, reading_format
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import FailureReason, UserAction
from indexer.ingestion.errors import IngestionError, ingestion_error
from indexer.ingestion.failures import DocumentFailed, RetryLater
from indexer.ingestion.formats import check_converted
from indexer.ingestion.runtime import document_prefix
from indexer.parsing.office_converter import CONVERSION_REVISION, ConversionError


def content_identity(document: Document) -> str:
    """What locally derived content is made from: the source, and for a converted one the converter revision."""
    suffix = f"-c{CONVERSION_REVISION}" if document.format in READ_AS else ""
    return f"{document.file.sha256}{suffix}"


def readable_object(document: Document) -> str:
    """The object key of the file that is read: the source, or what it was converted to."""
    if document.format not in READ_AS:
        return document.file.object_key
    return (f"{document_prefix(document.document_id)}/derived/"
            f"{content_identity(document)}.{reading_format(document.format).value}")


def convert_source(converter, document: Document, source: bytes) -> bytes:
    """The converted file of a legacy source, checked as an upload of its format is; or the document failure
    (3.15) / the retry that says why there is none."""
    target = reading_format(document.format)
    try:
        converted = converter(source, document.format.value, target.value)
    except ConversionError as error:
        if error.reason == "failed":
            raise DocumentFailed(
                FailureReason.CORRUPTED,
                make_error("INVALID_DOCUMENT", "파일이 손상되었거나 내용을 읽을 수 없어 변환하지 못했습니다.",
                           category=ErrorCategory.INVALID_REQUEST), UserAction.CONVERT_FORMAT) from error
        if error.reason == "timeout":
            raise DocumentFailed(
                FailureReason.EXTRACTION_LIMIT_EXCEEDED,
                ingestion_error("CONVERSION_TIMEOUT", "구형 Office 문서 변환이 시간 제한을 넘었습니다."),
                UserAction.CONVERT_FORMAT) from error
        raise RetryLater(ingestion_error("CONVERTER_UNAVAILABLE", "문서 변환기를 사용할 수 없습니다.")) from error
    with tempfile.TemporaryDirectory(prefix="converted-") as folder:
        path = Path(folder) / f"converted.{target.value}"
        path.write_bytes(converted)
        try:
            check_converted(path, target)
        except IngestionError as error:
            raise DocumentFailed(FailureReason.EXTRACTION_LIMIT_EXCEEDED if error.code == "ARCHIVE_LIMIT"
                                 else FailureReason.CORRUPTED, error.error, UserAction.CONVERT_FORMAT) from error
    return converted




def _generation_record(document_id, generation: int) -> str:
    return f"{document_prefix(document_id)}/derived/generation-{generation}"


def record_generation_source(put, document: Document, generation: int) -> None:
    """Which file a generation of a converted document was read from: what shows its evidence later reads that one,
    whichever revision the converter has by then (removed with the document, like the file itself)."""
    if document.format in READ_AS:
        put(_generation_record(document.document_id, generation), BytesIO(readable_object(document).encode()))


def generation_object(objects, document: Document, generation: int) -> str:
    """The object key of the file a generation was read from."""
    if document.format not in READ_AS:
        return document.file.object_key
    with objects.get(_generation_record(document.document_id, generation)) as stream:
        return stream.read().decode()
