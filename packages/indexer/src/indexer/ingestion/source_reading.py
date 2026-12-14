"""How a text source is read: the uploader's declaration (`SourceReading`, contract 2.4) and the reading in force.

Three things are kept apart, in three places:
- what was **declared**: `Document.source_reading`, set at upload and changed only by a retry of a failed document or
  by a reprocess that is published (`apply_change`). It holds the person's statements only;
- what was **applied** and by what it was decided: recorded with the result of the processing that read the file
  (`applied`, in the `extract` job result and the local content notes): the encoding with its basis (declared,
  signature, ascii, valid_utf8, ks_x_1001), the delimiter with its basis (declared, extension, structure) and the
  header (declared or not marked). A declaration is applied as it is; the basis says so;
- what a **reprocess** asks for: a `SourceReadingChange` (a field left out keeps, `auto` takes the declaration back),
  settled here against the document's current declaration and carried by the job (`payload.source_reading`) so that
  every read of that processing — the upload assessment, the extraction, the streamed load of a large table — uses
  the same reading. The document's declaration is replaced when that reprocess is published; if it fails, the
  document keeps its declaration and its published generation.

A change of reading changes the content the same file gives, so the security assessment of the source is not reused
for it (`fingerprint`, `SecurityAssessmentTarget.reading_key`).
"""
from collections.abc import Mapping
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.documents import Document, DocumentFormat, SourceReading, SourceReadingChange
from indexer.contract.errors import make_error
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.formats import TABULAR_TEXT_FORMATS, TEXT_FORMATS

AUTO = "auto"
FIELDS = ("text_encoding", "delimiter", "header")
APPLIES = {"text_encoding": TEXT_FORMATS, "delimiter": TABULAR_TEXT_FORMATS, "header": TABULAR_TEXT_FORMATS}
_WHERE = {"text_encoding": "TXT·Markdown·CSV·TSV", "delimiter": "CSV·TSV", "header": "CSV·TSV"}


def check_applies(reading: SourceReading | None, document_format: DocumentFormat) -> None:
    """`INVALID_REQUEST` for a declaration this format has nothing to apply it to."""
    for name in FIELDS:
        if reading is not None and getattr(reading, name) is not None and document_format not in APPLIES[name]:
            raise IngestionError(make_error("INVALID_REQUEST", f"{name} 지정은 {_WHERE[name]} 형식에만 쓸 수 있습니다."))


def declare(reading: SourceReading | Mapping[str, Any] | None, document_format: DocumentFormat) -> SourceReading | None:
    """The declaration of an upload."""
    if reading is None:
        return None
    try:
        declared = reading if isinstance(reading, SourceReading) else SourceReading.model_validate(dict(reading))
    except ValueError as error:
        raise IngestionError(make_error("INVALID_REQUEST", "source_reading 값이 올바르지 않습니다.")) from error
    check_applies(declared, document_format)
    return declared if declared.model_fields_set else None


def apply_change(current: SourceReading | None, change: SourceReadingChange | Mapping[str, Any] | None,
                 document_format: DocumentFormat) -> SourceReading | None:
    """The declaration a document has after `change`: what the change leaves out stays, `auto` takes a field back."""
    try:
        wanted = change if isinstance(change, SourceReadingChange) or change is None \
            else SourceReadingChange.model_validate(dict(change))
    except ValueError as error:
        raise IngestionError(make_error("INVALID_REQUEST", "source_reading 값이 올바르지 않습니다.")) from error
    values = dict(current.model_dump(exclude_none=True)) if current is not None else {}
    for name in FIELDS:
        value = getattr(wanted, name) if wanted is not None else None
        if value is None:
            continue
        if value == AUTO:
            values.pop(name, None)
        else:
            values[name] = value
    result = SourceReading.model_validate(values) if values else None
    check_applies(result, document_format)
    return result


def effective(document: Document, payload: Mapping[str, Any]) -> SourceReading | None:
    """The reading in force for a job: the one its reprocess settled (`payload.source_reading`, empty: none), else
    the document's own."""
    if "source_reading" in payload:
        raw = payload["source_reading"]
        return SourceReading.model_validate(raw) if raw else None
    return document.source_reading


def fingerprint(reading: SourceReading | None) -> str | None:
    """What a reading adds to the identity of the content a source gives (None: nothing declared)."""
    return canonical_hash(reading.to_contract()) if reading is not None and reading.model_fields_set else None
