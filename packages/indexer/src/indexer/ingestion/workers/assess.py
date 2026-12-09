"""`assess_security` job: upload assessment of the locally read content (contract 3.13 업로드; group 1 I-03).

- The content comes from `routes.local` (source structure or text layer only; no model reads the content before
  the approval decision). It is stored under the document's object prefix, keyed by the source hash, so a resumed
  or retried job and the `extract` job reuse it instead of reading the source again.
- One item per placed block (`security.make_item`: body text, or table values as markup and text), grouped by
  source unit: each unit is one processing unit of the first assessment.
- Units without readable content (scanned pages, images), units that draw images (PDF image objects, figure
  blocks) and XLSX sheets read as a stream (header and sample rows only, `routes.local`) are not fully assessed: `assessment_coverage` is `partial` with those units as `unconfirmed_ranges`,
  and their content is assessed before provision (4.9). `extract` sets the coverage again from the content it
  extracted, adding units it could not confirm and keeping the earlier ones (`refresh_coverage`). When nothing at all can
  be read, one empty item per document is passed; the assessor reports it as a failed assessment, which needs
  approval (3.13 승인 필요 판정 "실패").
- Nothing readable and no parser the document can use (`routes.layout.parser_available`): the approval rule above
  is unchanged, and `PARSER_UNAVAILABLE_WARNING` is set on the processing state so the status shows why nothing
  will be extracted after the decision (the `extract` job sets the warnings again).
- A transient provider error is retried by the job (3.13, 3.12); only the job's last attempt records the final
  assessment failure, which needs approval. Units recorded by an earlier attempt are not assessed again.
- After the assessment: `not_required`/`approved` → `extract` is enqueued; `pending`/`rejected` → the job ends
  and the document waits in `assessing_security` until the decision (`IngestionControl.on_approved`).
"""
import json
from collections.abc import Collection
from io import BytesIO

from indexer.contract.common import DocumentId
from indexer.contract.documents import Document
from indexer.contract.errors import make_error
from indexer.contract.ingestion import ApprovalState, ProcessingPhase
from indexer.contract.jobs import JobStatus
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import EvidenceKind, SourceUnitKind
from indexer.contract.values import Completeness, SourceLocation, SourceRange
from indexer.element_types.identity import source_unit_id
from indexer.ingestion.failures import JobStopped, RetryLater
from indexer.ingestion.parser_output import ParserOutput, read_blocks
from indexer.ingestion.routes.layout import PARSER_UNAVAILABLE_WARNING, parser_available
from indexer.ingestion.routes.local import LOCAL_CONTENT_VERSION, LocalContent, read_local
from indexer.ingestion.runtime import IngestionRuntime, document_prefix
from indexer.ingestion.scheduler.pipeline import extract_after
from indexer.ingestion.workers.context import JobContext
from indexer.ingestion.workers.inspect import specs_of
from indexer.security import AssessmentItem, assessment_value, coverage_of, make_item
from indexer.security.gateway_assessor import items_have_content
from indexer.store.documents.interface import DocumentRecord
from indexer.store.errors import StoreError

_FIGURES = {"figure", "chart", "image"}


def local_content_key(document: Document) -> str:
    """Immutable per source and reader version: content an earlier reader stored is not reused."""
    return f"{document_prefix(document.document_id)}/extract/local-v{LOCAL_CONTENT_VERSION}-{document.file.sha256}.json"


_LOCAL_PROGRESS = "local_content_key"


def load_local_content(ctx: JobContext, record: DocumentRecord) -> LocalContent:
    """The stored local content, or read it from the source now and store it (immutable key).

    An explicit reprocess (3.12) reads the source again with the current readers: an improved reader must not
    find the content of an earlier pass. Its result is kept under the attempt's own key and confirmed in the
    job's `progress` under the lease, so only a recovery of the same reprocess job reuses it (the fenced reuse
    of the layout parser result)."""
    if ctx.payload.get("reprocess") is not None:
        return _reprocess_local_content(ctx, record)
    objects, key = ctx.runtime.stores.objects, local_content_key(record.document)
    try:
        with objects.get(key) as stream:
            return LocalContent.from_json(json.loads(stream.read()))
    except StoreError as error:
        if error.code != "RESOURCE_NOT_FOUND":
            raise
    with ctx.source_file(record) as path:
        content = read_local(path, record.document.format)
    ctx.put_object(key, BytesIO(json.dumps(content.to_json(), ensure_ascii=False, sort_keys=True).encode()))
    return content


def _reprocess_local_content(ctx: JobContext, record: DocumentRecord) -> LocalContent:
    objects, progress = ctx.runtime.stores.objects, ctx.record.progress or {}
    if confirmed := progress.get(_LOCAL_PROGRESS):
        with objects.get(confirmed) as stream:
            return LocalContent.from_json(json.loads(stream.read()))
    with ctx.source_file(record) as path:
        content = read_local(path, record.document.format)
    key = ctx.put_object(f"{document_prefix(ctx.document_id)}/extract/local/{ctx.record.job_id}/"
                         f"attempt-{ctx.fence.fencing_token}.json",
                         BytesIO(json.dumps(content.to_json(), ensure_ascii=False, sort_keys=True).encode()))
    try:
        ctx.update_progress({_LOCAL_PROGRESS: key})
    except StoreError:
        ctx.runtime.stores.objects.delete(key)  # this attempt's own key: nobody else references it
        raise
    return content


def content_items(document_id: DocumentId, units: list[SourceUnit], output: ParserOutput,
                  image_unit_ids: Collection[str] = ()) -> tuple[list[AssessmentItem], list[SourceUnit]]:
    """Assessment items of the content in `output` (one per placed block: body text, or table values as markup and
    text) and the units holding content that no item covers: units without readable content, units with
    figures (the image itself is read by a later route, 3.13 이미지 속 글자) and `image_unit_ids`."""
    _, blocks = read_blocks(output)
    items: list[AssessmentItem] = []
    assessed_units: set[str] = set()
    unreadable_units: set[str] = set(image_unit_ids)
    for block in blocks:
        unit_id = source_unit_id(document_id, block.unit.unit_kind, block.unit.ordinal)
        if block.kind in _FIGURES:
            unreadable_units.add(unit_id)
            if not block.text:
                continue
        if not (block.text or block.html):
            continue
        location = SourceLocation(document_id=document_id, source_unit_id=unit_id, unit_kind=block.unit.unit_kind,
                                  page_number=block.page_number, sheet_name=block.sheet_name,
                                  a1_range=block.a1_range, slide_number=block.slide_number,
                                  paragraph_path=block.paragraph_path)
        source_range = SourceRange(document_id=document_id, source_unit_ids=[unit_id], source_locations=[location])
        if block.kind == "table":
            value = assessment_value(EvidenceKind.TABLE_VALUE, markup=block.html, text=block.text)
            items.append(make_item(source_range, EvidenceKind.TABLE_VALUE, value))
        else:
            items.append(make_item(source_range, EvidenceKind.BODY_TEXT,
                                   assessment_value(EvidenceKind.BODY_TEXT, text=block.text)))
        assessed_units.add(unit_id)
    unconfirmed = [unit for unit in units if unit.source_unit_id not in assessed_units
                   or unit.source_unit_id in unreadable_units]
    return items, unconfirmed


def assessment_items(document_id: DocumentId, document: Document, units: list[SourceUnit], content: LocalContent
                     ) -> tuple[list[AssessmentItem], Completeness]:
    """Items and coverage of the upload assessment over the locally read content."""
    output = ParserOutput(document_id, document.format, content.provider, content.elements, units=specs_of(units))
    image_pages = set(content.notes.get("image_pages", ()))
    image_units = [unit.source_unit_id for unit in units
                   if unit.unit_kind == SourceUnitKind.PAGE and unit.ordinal in image_pages]
    # Streamed XLSX sheets: only the header and a sample of rows were read for the assessment (`routes.local`).
    sampled = set(content.notes.get("partial_sheets", ()))
    image_units += [unit.source_unit_id for unit in units
                    if unit.unit_kind == SourceUnitKind.SHEET and unit.label in sampled]
    if content.notes.get("unlocated_attachments"):
        # The source does not identify a section for the attachment, so no
        # section can be ruled out as containing unassessed content.
        image_units += [unit.source_unit_id for unit in units]
    items, unconfirmed = content_items(document_id, units, output, image_units)
    if not items:  # nothing readable: one empty item, which the assessor reports as a failed assessment
        first = units[0]
        items.append(make_item(SourceRange(document_id=document_id, source_unit_ids=[first.source_unit_id]),
                               EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text="")))
    return items, coverage_of(document_id, [unit.source_unit_id for unit in unconfirmed])


def refresh_coverage(ctx: JobContext, output: ParserOutput) -> Completeness:
    """Add what the first pass extracted but nobody assessed to the coverage (`extract`), under the job's fence:
    units without an assessed item, units with figures, and pages the parser failed or could not read."""
    units = ctx.runtime.stores.documents.list_source_units(ctx.document_id)
    items, unconfirmed = content_items(ctx.document_id, units, output)
    unread_pages = set(output.failed_pages)
    unreadable = [unit.source_unit_id for unit in unconfirmed] + [
        unit.source_unit_id for unit in units if unit.unit_kind == SourceUnitKind.PAGE and unit.ordinal in unread_pages]
    state = ctx.runtime.security.refresh_coverage(ctx.document_id, [unit.source_unit_id for unit in units], items,
                                                  unreadable, ctx.fence)
    return state.assessment_coverage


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
    if "withheld" in outcome.statuses:  # the document was deleted or the write lost its assessment lease
        ctx.document()
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "보안 판별 기록이 반영되지 않았습니다."))
    if "incomplete" in outcome.statuses:  # another caller still runs the same unit
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "같은 범위의 보안 판별이 진행 중입니다."))
    ctx.checkpoint(approval_gate=False)
    if not items_have_content(items) and not parser_available(ctx.runtime.gateway, record.document):
        _warn(ctx, [PARSER_UNAVAILABLE_WARNING])
    state = outcome.state
    if state is None:
        raise JobStopped(JobStatus.CANCELLED)
    _decide_next(ctx.runtime, ctx, state.approval_state,
                 {"assessment_ids": list(outcome.recorded), "approval_state": state.approval_state.value,
                  "item_count": len(items)})
