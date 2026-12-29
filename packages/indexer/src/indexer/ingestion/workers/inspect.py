"""`inspect` job: pre-inspection and the complete source unit list (contract 3.1, 3.2, 3.15; group 1 I-06).

Reused signals (I-06 기존 코드 재사용): `inspection.inspect` (PDF pages, text layer vs. scan
candidates, encryption; HWP encryption bit; HWPX package checks) and `office_inspection.inspect_office` (XLSX
sheets, PPTX slides, archive limits). New here: the HWP distribution-document bit and the unit lists of
DOCX/HWP/HWPX/plain text, the pages of a TIFF. There is no document page limit (I-06 주의). Category judgment and region detection
(I-06 step 3, I-07) are not part of this pass: units are `not_classified`.
"""
import re
import sys
import zipfile
from dataclasses import replace
from pathlib import Path

import olefile

from indexer.contract.common import DocumentId
from indexer.contract.documents import READ_AS, DocumentFormat, reading_format
from indexer.contract.enums import SourceLayer
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import FailureReason, ProcessingPhase, SecurityAssessmentMode, UserAction
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import SourceUnitKind
from indexer.contracts import IndexerError
from indexer.element_types.identity import source_unit_id
from indexer.ingestion.errors import ingestion_error
from indexer.ingestion.failures import DocumentFailed
from indexer.ingestion.formats import TEXT_FORMATS
from indexer.ingestion.parser_output import UnitSpec, default_source_layer
from indexer.ingestion.scheduler.pipeline import assess_after, extract_after
from indexer.ingestion.workers.context import JobContext
from indexer.inspection import inspect as inspect_package
from indexer.office_inspection import inspect_office
from indexer.parsing.tiff_pages import page_count

HWP_ENCRYPTED, HWP_DISTRIBUTION = 0b10, 0b100
_HWP_SECTION = re.compile(r"Section(\d+)")
_HWPX_SECTION = re.compile(r"Contents/section(\d+)\.xml")

FAILURES = {
    "ENCRYPTED_FILE": (FailureReason.ENCRYPTED, UserAction.REUPLOAD_DECRYPTED),
    "DISTRIBUTION_RESTRICTED": (FailureReason.DISTRIBUTION_RESTRICTED, UserAction.CONVERT_FORMAT),
    "ARCHIVE_LIMIT": (FailureReason.EXTRACTION_LIMIT_EXCEEDED, UserAction.CONVERT_FORMAT),
    "INVALID_DOCUMENT": (FailureReason.CORRUPTED, UserAction.CONVERT_FORMAT),
    "INVALID_FORMAT": (FailureReason.UNSUPPORTED_FORMAT, UserAction.CONVERT_FORMAT),
}
_MESSAGES = {
    "ENCRYPTED_FILE": "암호가 설정된 문서입니다. 암호를 해제한 뒤 다시 올려 주세요.",
    "DISTRIBUTION_RESTRICTED": "배포용 HWP 문서는 내용을 읽을 수 없습니다. 일반 문서로 저장해 올려 주세요.",
    "ARCHIVE_LIMIT": "문서 내부 파일 크기 또는 개수 제한을 넘었습니다.",
    "INVALID_DOCUMENT": "파일 형식이 맞지 않거나 파일이 손상되었습니다.",
    "INVALID_FORMAT": "이 문서 형식은 처리하지 않습니다.",
}


def failure(code: str) -> DocumentFailed:
    reason, action = FAILURES[code]
    error = (ingestion_error(code, _MESSAGES[code]) if code != "INVALID_DOCUMENT"
             else make_error(code, _MESSAGES[code], category=ErrorCategory.INVALID_REQUEST))
    return DocumentFailed(reason, error, action)


def _hwp_units(path: Path) -> list[UnitSpec]:
    inspect_package(path, "hwp", sys.maxsize)  # header and encryption bit (raises IndexerError)
    try:
        with olefile.OleFileIO(str(path)) as document:
            flags = int.from_bytes(document.openstream("FileHeader").read(40)[36:40], "little")
            if flags & HWP_DISTRIBUTION:
                raise failure("DISTRIBUTION_RESTRICTED")
            sections = sorted(int(match.group(1)) for entry in document.listdir()
                              if len(entry) == 2 and entry[0] == "BodyText"
                              and (match := _HWP_SECTION.fullmatch(entry[1])))
    except OSError as error:
        raise failure("INVALID_DOCUMENT") from error
    if not sections:
        raise failure("INVALID_DOCUMENT")
    return [UnitSpec(SourceUnitKind.SECTION, number + 1) for number in sections]


def _hwpx_units(path: Path) -> list[UnitSpec]:
    inspect_package(path, "hwpx", sys.maxsize)
    with zipfile.ZipFile(path) as archive:
        sections = sorted((int(match.group(1)), name) for name in archive.namelist()
                          if (match := _HWPX_SECTION.fullmatch(name)))
    return [UnitSpec(SourceUnitKind.SECTION, number + 1, name) for number, name in sections]


def unit_specs(path: Path, document_format: DocumentFormat) -> list[UnitSpec]:
    """The complete source unit list of the stored source (3.2)."""
    layer = default_source_layer(document_format)
    try:
        if document_format == DocumentFormat.PDF:
            result = inspect_package(path, "pdf", sys.maxsize)
            return [UnitSpec(SourceUnitKind.PAGE, page, str(page),
                             SourceLayer.IMAGE if page in result.scan_candidates else SourceLayer.TEXT_LAYER)
                    for page in range(1, result.pages + 1)]
        if document_format in (DocumentFormat.PNG, DocumentFormat.JPEG):
            return [UnitSpec(SourceUnitKind.PAGE, 1, "1", SourceLayer.IMAGE)]
        if document_format == DocumentFormat.TIFF:  # one page per image of the file, each read as a page image
            return [UnitSpec(SourceUnitKind.PAGE, page, str(page), SourceLayer.IMAGE)
                    for page in range(1, page_count(path) + 1)]
        if document_format == DocumentFormat.XLSX:
            outline = inspect_office(path)
            return [UnitSpec(SourceUnitKind.SHEET, ordinal, sheet["name"], layer)
                    for ordinal, sheet in enumerate(outline["sheets"], 1)]
        if document_format == DocumentFormat.PPTX:
            outline = inspect_office(path)
            return [UnitSpec(SourceUnitKind.SLIDE, slide["number"], str(slide["number"]), layer)
                    for slide in outline["slides"]]
        if document_format == DocumentFormat.HWP:
            return [UnitSpec(spec.unit_kind, spec.ordinal, spec.label, layer) for spec in _hwp_units(path)]
        if document_format == DocumentFormat.HWPX:
            return [UnitSpec(spec.unit_kind, spec.ordinal, spec.label, layer) for spec in _hwpx_units(path)]
        if document_format in (DocumentFormat.DOCX, *TEXT_FORMATS):
            return [UnitSpec(SourceUnitKind.WHOLE_FILE, 1, None, layer)]
    except IndexerError as error:
        code = "ARCHIVE_LIMIT" if error.code in {"ARCHIVE_LIMIT", "UPLOAD_LIMIT"} else error.code
        raise failure(code if code in FAILURES else "INVALID_DOCUMENT") from error
    except (ValueError, KeyError, OSError, zipfile.BadZipFile) as error:  # TiffError is a ValueError
        raise failure("INVALID_DOCUMENT") from error
    raise failure("INVALID_FORMAT")


def source_units(document_id: DocumentId, specs: list[UnitSpec]) -> list[SourceUnit]:
    return [SourceUnit(source_unit_id=source_unit_id(document_id, spec.unit_kind, spec.ordinal),
                       document_id=document_id, unit_kind=spec.unit_kind, ordinal=spec.ordinal, label=spec.label,
                       source_layer=spec.source_layer, classification_state="not_classified", evidence_coverage=[])
            for spec in specs]


def specs_of(units: list[SourceUnit]) -> list[UnitSpec]:
    return [UnitSpec(unit.unit_kind, unit.ordinal, unit.label, unit.source_layer) for unit in units]


def run(ctx: JobContext) -> None:
    record = ctx.checkpoint()
    stores = ctx.runtime.stores
    stores.documents.transition(ctx.document_id, ProcessingPhase.INSPECTING,
                                expected={ProcessingPhase.UPLOADED, ProcessingPhase.INSPECTING}, fence=ctx.fence)
    with ctx.source_file(record) as path:
        specs = unit_specs(path, reading_format(record.document.format))
    if record.document.format in READ_AS:
        specs = [replace(spec, source_layer=SourceLayer.CONVERTED) for spec in specs]
    units = source_units(ctx.document_id, specs)
    stores.documents.put_source_units(ctx.document_id, units, ctx.fence)
    ctx.checkpoint()
    result = {"source_unit_count": len(units)}
    if ctx.runtime.security.mode() == SecurityAssessmentMode.CONTENT:
        # the content mode assesses the locally read content before anything is extracted (3.13)
        ctx.finish(result, phase=ProcessingPhase.ASSESSING_SECURITY, expected={ProcessingPhase.INSPECTING},
                   next_jobs=[assess_after(ctx.document_id, ctx.record.job_id, ctx.record.job.priority)])
        return
    # the document and disabled modes extract first and judge the document before its publication (3.13 #51)
    ctx.finish(result, phase=ProcessingPhase.EXTRACTING, expected={ProcessingPhase.INSPECTING},
               next_jobs=[extract_after(ctx.document_id, ctx.record.job_id, ctx.record.job.priority)])
