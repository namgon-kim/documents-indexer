"""The local reading of a source (the content `extract` builds from and reuses) and what it leaves unassessed.

- The content comes from `routes.local` (source structure or text layer only; no model reads it). It is stored
  under the document's object prefix, keyed by the source hash, so a resumed or retried job reuses it instead of
  reading the source again.
- Units an assessment does not cover are the `unconfirmed_ranges` of a `partial` `assessment_coverage`, each for
  a cause (#61 review R08): the generation's own (`unconfirmed_units`: no content, figures, charts and diagrams,
  regions not processed, image-layer pages, items not assessed) and the source's (`source_unconfirmed`: pages
  that draw pictures or have no text layer and attachments the source does not place — no later reading
  confirms them — and XLSX sheets only sampled, which are confirmed once their rows are read).
"""
import json
from collections.abc import Collection, Sequence
from io import BytesIO

from indexer.contract.common import DocumentId
from indexer.contract.documents import READ_AS, Document, DocumentFormat, SourceReading, reading_format
from indexer.contract.enums import ElementType, RegionStatus, SourceLayer
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import FailureReason, UserAction
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import SourceUnitKind
from indexer.ingestion.conversion import content_identity
from indexer.ingestion.failures import DocumentFailed
from indexer.ingestion.model_build import BuildOptions, ModelBuild, build_model
from indexer.ingestion.parser_output import ParserOutput
from indexer.ingestion.routes.local import LOCAL_CONTENT_VERSION, LocalContent, read_local
from indexer.ingestion.runtime import document_prefix
from indexer.ingestion.source_reading import effective, fingerprint
from indexer.ingestion.workers.context import JobContext
from indexer.ingestion.workers.inspect import specs_of
from indexer.security import AssessmentItem
from indexer.store.documents.interface import DocumentRecord
from indexer.store.errors import StoreError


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
    """The model input of locally read content (the extraction of an original or plain text format builds its
    model from it)."""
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
