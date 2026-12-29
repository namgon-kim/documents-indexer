"""`assess_security` job: upload assessment of the locally read content (contract 3.13 업로드; group 1 I-03).

- The content comes from `routes.local` (source structure or text layer only; no model reads the content before
  the approval decision). It is stored under the document's object prefix, keyed by the source hash, so a resumed
  or retried job and the `extract` job reuse it instead of reading the source again.
- What is assessed is what will be provided: a document model is built from the local content (`build_model`,
  never stored) and its check items are assessed (`model_items`: every element's and every source unit label's,
  `security.elements`), with the cells each table's dataset will store (`table_items`: the same grids the
  extraction builds the datasets from, `ingestion.table_sources`; #61 review R03). The extraction of an original
  format builds the same model and grids from the same content, so its items are already assessed; content read
  later (the layout parser, OCR, a streamed sheet's rows) is assessed by `extract` before its generation is
  published (#61).
- Units the assessment does not cover are the `unconfirmed_ranges` of a `partial` `assessment_coverage`, each for
  a cause (#61 review R08): the generation's own (`unconfirmed_units`: no content, figures, charts and diagrams,
  regions not processed, image-layer pages, items not assessed) and the source's (`source_unconfirmed`: pages
  that draw pictures or have no text layer and attachments the source does not place — no later reading
  confirms them — and XLSX sheets only sampled here, which the extraction confirms once their rows are
  assessed). When nothing at all can
  be read, one empty item per document is passed; the assessor reports it as a failed assessment, which needs
  approval (3.13 승인 필요 판정 "실패").
- Nothing readable, something for a reader to read (`_needed_readers`) and no model of that reader the document can
  use (`routes.layout.parser_available`): the approval rule above is unchanged, and the warning of each such reader
  (`layout_run.UNAVAILABLE_WARNINGS`) is set on the processing state so the status shows why it will not be read
  after the decision (the `extract` job sets the warnings again).
- A transient provider error is retried by the job (3.13, 3.12); only the job's last attempt records the final
  assessment failure, which needs approval. Units recorded by an earlier attempt are not assessed again.
- After the assessment: `not_required`/`approved` → `extract` is enqueued; `pending`/`rejected` → the job ends
  and the document waits in `assessing_security` until the decision (`IngestionControl.on_approved`).
"""
import json
import logging
from collections.abc import Collection, Sequence
from io import BytesIO

from indexer.contract.common import AttemptId, DocumentId, Generation
from indexer.contract.documents import READ_AS, Document, DocumentFormat, SourceReading, reading_format
from indexer.contract.enums import ElementType, RegionStatus, SourceLayer
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import ApprovalState, FailureReason, ProcessingPhase, UserAction
from indexer.contract.jobs import JobStatus
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import EvidenceKind, SourceUnitKind
from indexer.contract.values import Completeness, SourceRange
from indexer.ingestion.conversion import content_identity
from indexer.ingestion.failures import DocumentFailed, JobStopped, RetryLater
from indexer.ingestion.formats import NATIVE_FORMATS
from indexer.ingestion.model_build import BuildOptions, ModelBuild, build_model
from indexer.ingestion.parser_output import ParserOutput
from indexer.ingestion.routes.layout import parser_available, plan_units
from indexer.ingestion.routes.local import LOCAL_CONTENT_VERSION, LocalContent, read_local
from indexer.ingestion.routes.native_images import local_images
from indexer.ingestion.runtime import IngestionRuntime, document_prefix
from indexer.ingestion.scheduler.pipeline import extract_after
from indexer.ingestion.source_reading import effective, fingerprint
from indexer.ingestion.table_sources import table_sources
from indexer.ingestion.workers.context import JobContext
from indexer.ingestion.workers.inspect import specs_of
from indexer.ingestion.workers.layout_run import OCR, PARSER, UNAVAILABLE_WARNINGS
from indexer.security import NOT_COMPLETED, AssessmentItem, assessment_value, coverage_of, make_item
from indexer.security.elements import (
    TableCell,
    caption_item,
    element_check_items,
    table_block_items,
    unit_label_item,
)
from indexer.security.gateway_assessor import items_have_content
from indexer.store.base import new_uuid7
from indexer.store.documents.interface import DocumentRecord
from indexer.store.errors import StoreError
from indexer.tables.layers import CELL_COLUMNS, cell_rows
from indexer.tables.structure import analyze

LOG = logging.getLogger("indexer.ingestion.assess")
_HEADER = next(index for index, (name, _) in enumerate(CELL_COLUMNS) if name == "header")
_FIGURES = {"figure", "chart", "image"}


def _needed_readers(ctx, document, units: list[SourceUnit], content: LocalContent) -> set[str]:
    """The readers (`layout_run.PARSER`, `OCR`) the extraction has something for: those of the units it plans from
    this content, or the pictures of an Office or HWP document. A blank page or an empty text has none."""
    from indexer.ingestion import page_ocr

    read_as = reading_format(document.format)
    if read_as in NATIVE_FORMATS:
        return {OCR} if local_images(content) else set()
    applied = page_ocr.effective(document, ctx.payload, page_ocr.operator_default(ctx.runtime.gateway))
    planned = plan_units(read_as, specs_of(units), content, ctx.runtime.settings.layout_range_pages, None, applied)
    return {OCR if unit.reader_kind == "ocr" else PARSER for unit in planned}


def local_content_key(document: Document, reading: SourceReading | None = None) -> str:
    """Immutable per source, declared reading and reader version: content an earlier reader stored, or read
    another way (`ingestion.source_reading`), is not reused."""
    marker = fingerprint(reading)
    return (f"{document_prefix(document.document_id)}/extract/local-v{LOCAL_CONTENT_VERSION}-{content_identity(document)}"
            f"{f'-r{marker[-16:]}' if marker else ''}.json")


_LOCAL_PROGRESS = "local_content_key"


def load_local_content(ctx: JobContext, record: DocumentRecord) -> LocalContent:
    """The stored local content, or read it from the source now and store it (immutable key).

    An explicit reprocess (3.12) reads the source again with the current readers: an improved reader must not
    find the content of an earlier pass. Its result is kept under the attempt's own key and confirmed in the
    job's `progress` under the lease, so only a recovery of the same reprocess job reuses it (the fenced reuse
    of the layout parser result)."""
    if ctx.payload.get("reprocess") is not None:
        return _reprocess_local_content(ctx, record)
    reading = effective(record.document, ctx.payload)
    objects, key = ctx.runtime.stores.objects, local_content_key(record.document, reading)
    try:
        with objects.get(key) as stream:
            return LocalContent.from_json(json.loads(stream.read()))
    except StoreError as error:
        if error.code != "RESOURCE_NOT_FOUND":
            raise
    with ctx.source_file(record) as path:
        content = read_local(path, reading_format(record.document.format), reading)
    ctx.put_object(key, BytesIO(json.dumps(content.to_json(), ensure_ascii=False, sort_keys=True).encode()))
    return content


def _reprocess_local_content(ctx: JobContext, record: DocumentRecord) -> LocalContent:
    objects, progress = ctx.runtime.stores.objects, ctx.record.progress or {}
    if confirmed := progress.get(_LOCAL_PROGRESS):
        with objects.get(confirmed) as stream:
            return LocalContent.from_json(json.loads(stream.read()))
    with ctx.source_file(record) as path:
        content = read_local(path, reading_format(record.document.format), effective(record.document, ctx.payload))
    key = ctx.put_object(f"{document_prefix(ctx.document_id)}/extract/local/{ctx.record.job_id}/"
                         f"attempt-{ctx.fence.fencing_token}.json",
                         BytesIO(json.dumps(content.to_json(), ensure_ascii=False, sort_keys=True).encode()))
    try:
        ctx.update_progress({_LOCAL_PROGRESS: key})
    except StoreError:
        ctx.runtime.stores.objects.delete(key)  # this attempt's own key: nobody else references it
        raise
    return content


_UNREAD_ELEMENTS = frozenset({ElementType.FIGURE, ElementType.CHART, ElementType.DIAGRAM})
_UNREAD_REGIONS = frozenset({RegionStatus.FAILED, RegionStatus.DEFERRED})


def local_output(document_id: DocumentId, document_format: DocumentFormat, content: LocalContent,
                 units: list[SourceUnit]) -> ParserOutput:
    """The model input of locally read content: the upload assessment and the extraction of an original or plain
    text format build their models from it, so both get the same elements."""
    return ParserOutput(document_id, reading_format(document_format), content.provider, content.elements,
                        units=specs_of(units), absent_kinds=frozenset(content.notes.get("absent_kinds", ())),
                        converted=document_format in READ_AS)


def build_or_fail(output: ParserOutput, options: BuildOptions) -> ModelBuild:
    try:
        return build_model(output, options)
    except (ValueError, TypeError) as error:  # content that cannot be placed on the source units
        raise DocumentFailed(FailureReason.INTERNAL, make_error("INTERNAL_ERROR", "문서 모델을 만들 수 없습니다.",
                                                                 category=ErrorCategory.INTERNAL),
                             UserAction.CONTACT_OPERATOR) from error


def model_items(elements: Sequence[AssessmentItem], units: list[SourceUnit]
                ) -> tuple[list[AssessmentItem], set[str]]:
    """The items to assess (the elements' items in model order, then the source unit labels) and the units that
    hold element content."""
    covered = {unit_id for item in elements for unit_id in item.source_range.source_unit_ids or ()}
    labels = [item for unit in units if (item := unit_label_item(unit)) is not None]
    return [*elements, *labels], covered


def unconfirmed_units(build: ModelBuild, units: list[SourceUnit], covered: set[str], items: Sequence[AssessmentItem],
                      assessed: Sequence[bool] | None = None, extra: Collection[str] = ()) -> list[str]:
    """The units an assessment of `build` does not cover (3.13 `assessment_coverage`): units without element
    content, units holding images, figures, charts or diagrams (the image itself is not assessed), units with a
    region not processed (`failed`, `deferred`), image-layer units (a scan: what its picture shows besides the text
    read is not assessed), units of items not assessed (`assessed`, when known) and `extra`."""
    missing = set(extra)
    missing |= {location.source_unit_id for element in build.elements if element.element_type in _UNREAD_ELEMENTS
                for location in element.source_locations}
    missing |= {region.source_unit_id for region in build.regions if region.status in _UNREAD_REGIONS}
    if assessed is not None:
        missing |= {unit_id for item, done in zip(items, assessed, strict=True) if not done
                    for unit_id in item.source_range.source_unit_ids or ()}
    return [unit.source_unit_id for unit in units if unit.source_unit_id in missing
            or unit.source_unit_id not in covered or unit.source_layer == SourceLayer.IMAGE]


def source_unconfirmed(units: list[SourceUnit], content: LocalContent) -> tuple[set[str], set[str]]:
    """Units the source leaves unconfirmed (module doc), by cause:

    - no later reading confirms them: pages that draw pictures and pages without a text layer (their content is
      read only from their rendering, so what they show besides the text recognized is not assessed: #51 — the
      presence of text never confirms a whole page), and, when the source does not place an attachment in a
      section, every unit;
    - the XLSX sheets (or the whole CSV/TSV file) the local reading only sampled (a streamed table: its header and a
      few rows), which the
      extraction confirms once their rows are assessed (returned apart)."""
    if content.notes.get("unlocated_attachments"):
        # The source does not identify a section for the attachment, so no
        # section can be ruled out as containing unassessed content.
        return {unit.source_unit_id for unit in units}, set()
    image_pages = set(content.notes.get("image_pages", ()))
    text_pages = {item.get("page") for item in content.elements if str((item.get("content") or {}).get("text") or "").strip()}
    sampled = set(content.notes.get("partial_sheets", ()))
    return ({unit.source_unit_id for unit in units if unit.unit_kind == SourceUnitKind.PAGE
             and (unit.ordinal in image_pages or unit.ordinal not in text_pages)},
            {unit.source_unit_id for unit in units
             if (unit.unit_kind == SourceUnitKind.SHEET and unit.label in sampled)
             or (unit.unit_kind == SourceUnitKind.WHOLE_FILE and content.notes.get("partial_whole_file"))})


def table_items(output: ParserOutput, build: ModelBuild) -> dict[str, list[AssessmentItem]]:
    """By table element: the items of the cells its dataset will store (`ingestion.table_sources`: XLSX regions with
    their stored values, tables merged across pages) and of the dataset's caption — the one reading of the table
    assessed as its targets (#61 review R02-1). A streamed sheet's rows are read by the extraction only; a grid that
    cannot be made is that table's failure: its element's own items stand."""
    by_id = {element.element_id: element for element in build.elements}
    items: dict[str, list[AssessmentItem]] = {}
    for element_id, source in table_sources(output, build).items():
        if not callable(source):
            continue  # a streamed sheet
        try:
            grid = source()
            structure = analyze(grid)
            # the cells layer the dataset builder writes from this grid (`tables.layers.cell_rows`): the same
            # cells, values and header marks, so extraction finds them assessed
            rows = list(cell_rows(grid, structure))
        except Exception as error:  # noqa: BLE001 - the dataset of this table fails the same way; its element stands
            LOG.info("table %s: no grid for the upload assessment (%s)", element_id, type(error).__name__)
            continue
        caption = structure.caption
        location = by_id[element_id].source_locations[0]
        found = table_block_items(location, element_id, [
            TableCell(row[0], row[1], row[2], row[3], row[4], row[5], bool(row[_HEADER])) for row in rows])
        if caption:
            found.append(caption_item(location, caption, element_id))
        items[element_id] = found
    return items


def assessment_items(document_id: DocumentId, document: Document, units: list[SourceUnit], content: LocalContent
                     ) -> tuple[list[AssessmentItem], Completeness]:
    """Items and coverage of the upload assessment over the locally read content (module doc)."""
    # items depend on the elements only, never on the generation or the document's metadata options
    output = local_output(document_id, document.format, content, units)
    build = build_or_fail(output, BuildOptions(generation=Generation(0), attempt_id=AttemptId(new_uuid7())))
    # a table whose dataset grid is made is assessed as that grid only, never also as its element's cells: one
    # reading of the same data is one target (#61 review R02-1)
    tables = table_items(output, build)
    items, covered = model_items([item for element in build.elements
                                  for item in tables.get(element.element_id) or element_check_items(element)], units)
    unread, sampled = source_unconfirmed(units, content)
    unconfirmed = unconfirmed_units(build, units, covered, items, extra=unread | sampled)
    if not items:  # nothing readable: one empty item, which the assessor reports as a failed assessment
        first = units[0]
        items.append(make_item(SourceRange(document_id=document_id, source_unit_ids=[first.source_unit_id]),
                               EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text="")))
    return items, coverage_of(document_id, unconfirmed)


def _warn(ctx: JobContext, warnings: list[str]) -> None:
    """Set the processing state's warnings while the document is still in `assessing_security`; a decision that
    already moved it on leaves them to the `extract` job."""
    try:
        ctx.runtime.stores.documents.transition(ctx.document_id, ProcessingPhase.ASSESSING_SECURITY,
                                                expected={ProcessingPhase.ASSESSING_SECURITY}, fence=ctx.fence,
                                                quality_warnings=warnings)
    except StoreError as error:
        if error.code != "PHASE_MISMATCH":
            raise


def _decide_next(runtime: IngestionRuntime, ctx: JobContext, approval: ApprovalState, result: dict) -> None:
    if approval in (ApprovalState.NOT_REQUIRED, ApprovalState.APPROVED):
        ctx.finish(result, phase=ProcessingPhase.EXTRACTING,
                   expected={ProcessingPhase.ASSESSING_SECURITY, ProcessingPhase.EXTRACTING},
                   next_jobs=[extract_after(ctx.document_id, ctx.record.job_id, ctx.record.job.priority)])
    elif approval in (ApprovalState.PENDING, ApprovalState.REJECTED):
        ctx.finish(result)  # held for the decision (3.13); no extract job before it
    else:
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "보안 판별이 아직 끝나지 않았습니다."))


def run(ctx: JobContext) -> None:
    record = ctx.checkpoint()
    stores = ctx.runtime.stores
    units = stores.documents.list_source_units(ctx.document_id)
    if not units:
        raise RetryLater(make_error("INTERNAL_ERROR", "원본 단위 목록이 없습니다."))
    content = load_local_content(ctx, record)
    items, coverage = assessment_items(ctx.document_id, record.document, units, content)
    ctx.checkpoint()
    retry = ctx.runtime.settings.retry
    last_attempt = retry.next_available_at(ctx.record.job.attempt_count, ctx.runtime.clock()) is None
    outcome = ctx.runtime.security.assess(ctx.document_id, items, trigger="upload",
                                          requested_by=record.document.owner, coverage=coverage,
                                          defer_transient=not last_attempt)
    # the document was deleted or the write lost its assessment lease
    if {"withheld", "unavailable"} & set(outcome.statuses):
        ctx.document()
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "보안 판별 기록이 반영되지 않았습니다."))
    if NOT_COMPLETED & set(outcome.statuses):  # another caller still runs the same unit
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "같은 범위의 보안 판별이 진행 중입니다."))
    ctx.checkpoint(approval_gate=False)
    if not items_have_content(items):
        needed = _needed_readers(ctx, record.document, units, content)
        missing = [warning for reader, warning in UNAVAILABLE_WARNINGS.items() if reader in needed
                   and not parser_available(ctx.runtime.gateway, record.document, ocr=reader == OCR)]
        if missing:
            _warn(ctx, missing)
    state = outcome.state
    if state is None:
        raise JobStopped(JobStatus.CANCELLED)
    _decide_next(ctx.runtime, ctx, state.approval_state,
                 {"assessment_ids": list(outcome.recorded), "approval_state": state.approval_state.value,
                  "item_count": len(items)})
