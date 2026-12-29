"""`extract` job: first-pass extraction, model construction and the quality gate (contract 3.1 `extracting`;
group 1 I-09 minimal gate, plan P-02 model build).

- Native and plain-text formats reuse the content the assessment read (`assess.load_local_content`); the pictures an
  Office or HWP document places are each sent alone for OCR through the same route (`routes.layout`, units = pictures)
  and their text follows them as elements of the structure the source gave. Page formats
  go through the layout route (`routes.layout`): by default the text is the local reading's and the image parser reads
  the pictures; when the document asks for the whole-document parser it reads the pages in ranges, and a page it could
  not read keeps the local reading.
  The units
  are read one at a time under the job's control and each result is confirmed in the job's `progress` under the
  lease as it arrives (`workers.layout_run`), so a retried, resumed or reclaimed job reads only what is left, and a
  result written after the lease was lost is never reused (nor kept, when the document was deleted meanwhile).
- No usable parser for the document (no gateway, or the gateway decides none under the document's policy and
  settings; contract 1.10 rule 4): the model is built from the local reading (the text layer), the pages without
  text and the images become `deferred` regions (3.5), and `PARSER_UNAVAILABLE_WARNING` is added to the quality
  warnings. A
  provider that fails or times out is transient and retried as before; a page or image whose reading keeps failing
  is recorded as failed and told in the model.
- Every attempt builds into a newly issued generation under that generation's lease (`ModelStore`), seals it
  and only then completes the job; an abandoned attempt leaves a `preparing` generation nobody publishes.
- The generation's content is assessed before it is published (#61): a dataset table's cells while its dataset
  writes them (`security.elements.TableItems` fed by the builder, assessed as they come through
  `SecurityService.assessing`: the values the dataset stores and serves, never a second reading of the source;
  #61 review R03, R09), then the check items of every other element and source unit label not assessed yet
  (`assess_generation`) — content the layout parser or OCR read. An original format's items were assessed at
  upload (the same model and the same table grids from the same content). A result that needs approval makes the
  `publish` job wait for the decision (3.12): from the dataset build on, checkpoints do not stop for approval.
  Transient errors are retried by the job; its last attempt records the final failure.
- The generation's `assessment_coverage` is computed from its content after that assessment
  (`coverage_of_generation`: each unconfirmed unit for a cause the generation still has; #61 review R08) and
  handed to `publish`, which records it with the publication.
- A reprocess (3.12) runs its model calls (extraction, assessment, embedding) under the requester's policy
  combined with the document's (`JobContext.processing_document`).
- Quality gate: a failed gate either holds the document for review (`held_for_review`, no publication) or
  publishes with `quality_warnings`, as the operator's policy says.
"""
import logging
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace

from indexer.contract.common import Actor, AttemptId
from indexer.contract.datasets import DatasetGeneration
from indexer.contract.documents import DocumentFormat, reading_format
from indexer.contract.enums import ElementType
from indexer.contract.errors import make_error
from indexer.contract.ingestion import ApprovalState, ProcessingPhase, SecurityAssessmentMode
from indexer.contract.model import TableFragment
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import Completeness, CoverageGapReason, ElementRange, ElementRef, RowRange
from indexer.datasets.build import DatasetBuilder, StreamSource
from indexer.datasets.elements import dataset_element
from indexer.ingestion.conversion import record_generation_source
from indexer.ingestion.failures import RetryLater
from indexer.ingestion.formats import LOCAL_FORMATS, NATIVE_FORMATS
from indexer.ingestion.model_build import BuildOptions, replace_elements
from indexer.ingestion.parser_output import ParserOutput
from indexer.ingestion.quality import evaluate
from indexer.ingestion.routes.layout import PARSER_UNAVAILABLE_WARNING
from indexer.ingestion.routes.native_images import local_images
from indexer.ingestion.scheduler.pipeline import publish_after
from indexer.ingestion.source_reading import effective, fingerprint
from indexer.ingestion.table_preview import table_previews
from indexer.ingestion.table_sources import continuation_chains, table_sources
from indexer.ingestion.workers.assess import (
    build_or_fail,
    load_local_content,
    local_output,
    model_items,
    source_unconfirmed,
    unconfirmed_units,
)
from indexer.ingestion.workers.context import JobContext
from indexer.ingestion.workers.inspect import specs_of
from indexer.ingestion.workers.layout_run import LayoutRun
from indexer.search.overview import content_units, document_order
from indexer.security import NOT_COMPLETED, AssessmentItem, coverage_of
from indexer.security.elements import (
    TableItems,
    content_unit_item,
    element_check_items,
    table_check_items,
    unit_label_item,
)
from indexer.store.base import new_uuid7
from indexer.store.documents.interface import DocumentRecord
from indexer.tables.sources import a1

LOG = logging.getLogger("indexer.ingestion.extract")

TABLE_DATASET_FAILED = "table_dataset_failed"  # quality warning: a table's dataset could not be built
UNCONVERTED_WARNINGS = {  # quality warnings, by what the content records as not converted (`_unconverted`)
    "chart": "차트 {}개는 변환하지 않았습니다. 차트의 값과 모양은 읽지 않았습니다.",
    "picture": "그림 {}개는 읽지 못했습니다.",
    "object": "개체 {}개(첨부·도식 등)는 읽지 않았습니다.",
}


def _fresh(ctx: JobContext, run: LayoutRun) -> int | None:
    return run.fresh if (ctx.payload.get("reprocess") or {}).get("scope") == "unprocessed" else None


def parser_output(ctx: JobContext, record: DocumentRecord
                  ) -> tuple[ParserOutput, str | None, int | None, dict | None]:
    """The first-pass input, the gateway's cause when it was read without a parser, and — for a reprocess of the
    unprocessed ranges only (3.12 `scope = unprocessed`) — how many units this job read itself, and how the pages and
    images were read (`LayoutRun.provenance`)."""
    document = record.document
    units = ctx.runtime.stores.documents.list_source_units(ctx.document_id)
    specs = specs_of(units)
    content = load_local_content(ctx, record)
    read_as = reading_format(document.format)
    if read_as in LOCAL_FORMATS:
        output = local_output(ctx.document_id, document.format, content, units)
        if read_as not in NATIVE_FORMATS or not local_images(content):
            return output, None, None, None
        # the structure is read from the source as before; each picture alone is sent for OCR (`routes.layout`)
        run = LayoutRun(ctx, record, specs, content)
        assembly, no_parser = run.run()
        return (replace(output, elements=assembly.elements, parser_provider=assembly.provider), no_parser,
                _fresh(ctx, run), run.provenance())
    run = LayoutRun(ctx, record, specs, content)
    assembly, no_parser = run.run()
    return ParserOutput(ctx.document_id, document.format, assembly.provider or content.provider, assembly.elements,
                        page_count=sum(unit.unit_kind == SourceUnitKind.PAGE for unit in units),
                        failed_pages=frozenset(assembly.failed_pages), units=specs,
                        source_text_recall=assembly.text_recall,
                        incomplete_pages=frozenset(assembly.incomplete_pages),
                        layout_pages=frozenset(assembly.layout_pages)), no_parser, _fresh(ctx, run), \
        run.provenance()


def _table_sources(ctx: JobContext, record: DocumentRecord, output: ParserOutput, build) -> dict:
    """element id → what its dataset is built from (`ingestion.table_sources`): a streamed sheet's region becomes
    its stream from the source."""
    sources = table_sources(output, build)
    return {element_id: _stream_source(ctx, record, source) if isinstance(source, Mapping) else source
            for element_id, source in sources.items()}


def _fragments(build, element, built) -> list | None:
    """The fragments of a merged table's first element: one per part, in rows of the merged grid."""
    chain = next((chain for chain in continuation_chains(build) if chain[0] == element.element_id), None)
    grid_fragments = built.grid_fragments
    if chain is None or len(grid_fragments) != len(chain):
        return None
    by_id = {item.element_id: item for item in build.elements}
    return [TableFragment(source_unit_id=by_id[element_id].source_locations[0].source_unit_id,
                          row_range=RowRange(start_row=part.first_row, end_row=part.last_row))
            for element_id, part in zip(chain, grid_fragments, strict=True)]


def _stream_source(ctx: JobContext, record: DocumentRecord, region: Mapping) -> StreamSource:
    from indexer.parsing.xlsx_stream import WorkbookStream, data_sheet_from_json

    sheet = region["stream"]["sheet"]
    width = len(region["stream"]["columns"])
    delimited = region["stream"].get("format") == "csv"  # a CSV/TSV file's table, not a sheet of a workbook

    @contextmanager
    def rows():
        if delimited:
            from indexer.parsing.delimited import DelimitedFile, iter_data_rows

            nominal = "\t" if record.document.format == DocumentFormat.TSV else ","
            with ctx.source_file(record) as path:  # read as the assessment and the scan read it: the same reading
                yield iter_data_rows(DelimitedFile(path, nominal, effective(record.document, ctx.payload)),
                                     data_sheet_from_json(sheet))
            return
        with ctx.source_file(record) as path, WorkbookStream(path) as book:
            yield book.iter_data_rows(data_sheet_from_json(sheet))

    headers = {a1(cell["address"])[1]: cell for cell in region.get("cells") or () if cell.get("address")}
    return StreamSource(sheet=region["sheet"], header_row=sheet["header_row"], left=sheet["left"],
                        right=sheet["left"] + width - 1, headers=headers, row_count=sheet["row_count"], rows=rows,
                        caption=region.get("title_text"))


def _build_datasets(ctx: JobContext, record: DocumentRecord, output: ParserOutput, generation, build,
                    fencing_token: int, assessing) -> tuple[dict, dict[str, list[AssessmentItem]]]:
    """Every table element → a dataset under the generation lease (design table-datasets §6.4); the generation's
    summary is recorded last, so its publication can check that each table has a ready or failed dataset. Each
    dataset's cells are assessed while they are written (`assessing`, module doc); the check items of each ready
    dataset (without their content) come back by element id."""
    store = ctx.runtime.stores.table_datasets
    if store is None:
        return {}, {}
    sources = _table_sources(ctx, record, output, build)

    def checkpoint():
        # an assessment result that needs approval leaves the decision to the `publish` job (module doc)
        return ctx.checkpoint(approval_gate=False)

    builder = DatasetBuilder(ctx.runtime.stores.objects, store, checkpoint=checkpoint)
    by_id = {element.element_id: element for element in build.elements}
    built, checks = {}, {}
    for element_id, source in sources.items():
        element = by_id[element_id]
        items = TableItems(element.source_locations[0], element_id,
                           assessing.add if assessing is not None else lambda item: None)
        built[element_id] = builder.build(ctx.document_id, generation, element_id, element.source_locations[0],
                                          source, fencing_token, cells=items.add)
        dataset = built[element_id].dataset
        LOG.info("dataset %s of document %s %s: %s rows x %s columns (%s, %s)", dataset.dataset_id,
                 ctx.document_id, dataset.status, dataset.row_count, dataset.column_count, dataset.shape,
                 dataset.structure_state)
        if dataset.status == "ready":
            checks[element_id] = items.close(caption=dataset.caption)
        checkpoint()
    ready = sum(1 for item in built.values() if item.dataset.status == "ready")
    if ready < len(built):
        LOG.warning("document %s: %s of %s table datasets failed", ctx.document_id, len(built) - ready, len(built))
    store.record_generation(DatasetGeneration(document_id=ctx.document_id, generation=generation,
                                              table_count=len(built), ready_count=ready,
                                              failed_count=len(built) - ready), fencing_token)
    return built, checks


def _assessing_options(ctx: JobContext, record: DocumentRecord, generation) -> dict:
    requested = ctx.payload.get("requested_by")
    retry = ctx.runtime.settings.retry
    last_attempt = retry.next_available_at(ctx.record.job.attempt_count, ctx.runtime.clock()) is None
    reprocess = ctx.payload.get("reprocess") is not None
    # the first pass is part of the upload assessment (3.13: its target names no generation); a reprocess names
    # the generation it assesses
    return {"trigger": "reprocess" if reprocess else "upload",
            "requested_by": Actor.model_validate(requested) if requested else record.document.owner,
            "request_policy": ctx.request_policy, "generation": generation if reprocess else None,
            "defer_transient": not last_attempt}


REST_CHARS = 8000  # the text of one unit of the elements outside the overview's units


def _rest_items(elements, in_units: set[str]) -> list[AssessmentItem]:
    """The text the overview's units leave out (headings without content of their own, page headers and footers,
    captions and other roles the overview does not summarize) as units of their own: it is content too and may
    carry a marking (3.13 #51: the whole document is judged). Each distinct text once, in reading order, in units of
    at most `REST_CHARS`. A table is read only as its preview (`table_preview`), never as its search summary."""
    units, lines, held, size, seen = [], [], [], 0, set()
    for element in document_order(elements):
        text = " ".join((element.text or "").split())
        if (element.element_id in in_units or element.element_type == ElementType.TABLE or not text
                or text in seen):
            continue
        seen.add(text)
        if lines and size + len(text) > REST_CHARS:
            units.append(content_unit_item("", "\n".join(lines), held, None))
            lines, held, size = [], [], 0
        lines.append(text)
        held.append(element)
        size += len(text) + 1
    if lines:
        units.append(content_unit_item("", "\n".join(lines), held, None))
    return units


def _table_ranges(previews, elements, generation) -> list[ElementRef]:
    """The rows of each table its preview left out (3.13 #51: the header and first rows are judged), and every
    dataset table whose rows could not be read, as unassessed table ranges."""
    by_id = {element.element_id: element for element in elements}

    def ref(element_id, rows=None):
        element = by_id[element_id]
        return ElementRef(document_id=element.document_id, generation=generation, element_id=element_id,
                          element_type=element.element_type,
                          range=ElementRange(kind="row_range", row_range=RowRange(start_row=rows[0], end_row=rows[1]))
                          if rows else None)

    ranges = [ref(element_id, (preview.first_omitted_row, preview.last_row))
              for element_id, preview in previews.previews.items() if preview.omitted_rows]
    return ranges + [ref(element_id) for element_id in previews.unread]


def classify_document(ctx: JobContext, record: DocumentRecord, output: ParserOutput, build, checks: dict,
                      generation, content):
    """The `document`/`disabled`-mode assessment of the generation (contract 3.13 #51; module doc): the content in
    the overview's units (`search.overview.content_units`, each table as its header and first rows:
    `ingestion.table_preview`), the text those units leave out and the source units' labels, judged as one document
    version by `SecurityService.assess_document`. The coverage is the generation's by what was judged successfully
    (or the reused judgment covers): every other unit, the rows a table preview left out, pictures, unread regions,
    failed pages stay unassessed. Returns (coverage, state, the id of the record that judged this generation or None)."""
    security = ctx.runtime.security
    units = ctx.runtime.stores.documents.list_source_units(ctx.document_id)
    previews = table_previews(ctx.runtime.stores, build.elements)
    found = content_units(build.elements, previews.texts())
    judged = [content_unit_item(unit.heading, unit.text, unit.elements, unit.section_id) for unit in found]
    judged += _rest_items(build.elements, {element.element_id for unit in found for element in unit.elements})
    judged += [item for unit in units if (item := unit_label_item(unit)) is not None]
    table_ranges = _table_ranges(previews, build.elements, generation)

    def coverage(done) -> Completeness:
        if done is None:  # nothing of the document was ever judged (the disabled mode)
            return Completeness(state="unknown", reasons=[CoverageGapReason.NOT_CLASSIFIED])
        done = set(done)
        covered = {unit_id for index, item in enumerate(judged) if index in done and item.subject is not None
                   and item.subject.kind == "content_unit" for unit_id in item.source_range.source_unit_ids or ()}
        base = coverage_of_generation(ctx.document_id, build, units, covered, judged,
                                      [index in done for index in range(len(judged))], content,
                                      output.failed_pages, checks)
        if not table_ranges:
            return base
        return Completeness(state="partial", reasons=list(dict.fromkeys([*base.reasons,
                                                                         CoverageGapReason.UNPROCESSED])),
                            unconfirmed_ranges=[*(base.unconfirmed_ranges or []), *table_ranges])

    options = _assessing_options(ctx, record, generation)
    reprocess = ctx.payload.get("reprocess") or {}
    outcome = security.assess_document(
        ctx.document_id, judged, trigger=options["trigger"], requested_by=options["requested_by"],
        generation=generation, coverage=coverage, request_policy=options["request_policy"],
        reassessment_id=ctx.record.job_id if reprocess.get("from_step") == "assess_security" else None,
        defer_transient=options["defer_transient"],
        reading_key=fingerprint(effective(record.document, ctx.payload)))
    if outcome.status == "unavailable":  # the document was deleted or the write lost its lease
        ctx.document()
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "보안 판별 기록이 반영되지 않았습니다."))
    if outcome.status == "incomplete":  # another caller runs the same assessment, or no model the request allows
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "같은 문서의 보안 판별이 진행 중입니다."))
    judged_here = outcome.status in ("assessed", "reused")  # a kept or skipped record judged no generation
    return outcome.coverage, outcome.state, outcome.assessment_id if judged_here else None


def _settled(ctx: JobContext, statuses) -> None:
    if {"withheld", "unavailable"} & set(statuses):  # the document was deleted or the write lost its lease
        ctx.document()
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "보안 판별 기록이 반영되지 않았습니다."))
    if NOT_COMPLETED & set(statuses):  # another caller still runs the same items
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "같은 범위의 보안 판별이 진행 중입니다."))


def assess_generation(ctx: JobContext, record: DocumentRecord, output: ParserOutput, build, checks: dict,
                      generation, content) -> Completeness:
    """Assess what the generation will provide and is not assessed yet (module doc; a dataset table's items were
    assessed while its dataset was built), then its coverage."""
    security = ctx.runtime.security
    units = ctx.runtime.stores.documents.list_source_units(ctx.document_id)
    elements = [item for element in build.elements if element.element_id not in checks
                for item in element_check_items(element)]
    assess, _ = model_items(elements, units)
    outcome = security.assess(ctx.document_id, assess, **_assessing_options(ctx, record, generation))
    _settled(ctx, outcome.statuses)
    # the dataset tables' items (recorded with their elements) count for the coverage too
    items, covered = model_items([*elements, *(item for found in checks.values() for item in found)], units)
    return coverage_of_generation(ctx.document_id, build, units, covered, items,
                                  security.assessed(ctx.document_id, items), content, output.failed_pages, checks)


def coverage_of_generation(document_id, build, units, covered: set[str], items, assessed, content,
                           failed_pages, checks: dict) -> Completeness:
    """The generation's `assessment_coverage` (3.13; #61 review R08): a unit is unconfirmed for a cause the
    generation still has — no content, figures, regions not processed, an image layer, items not assessed, a page
    the parser failed — or for a cause of the source (`assess.source_unconfirmed`): a page that draws pictures or
    has no text layer, attachments the source does not place, a sheet only sampled whose dataset was not built
    here. What an earlier
    pass left unconfirmed for a cause this generation no longer has (a sheet only sampled at upload whose rows are
    now assessed) is confirmed; nothing is kept only because it was unconfirmed before."""
    unread, sampled = source_unconfirmed(units, content)
    streamed = {build_element.source_locations[0].source_unit_id for build_element in build.elements
                if build_element.element_id in checks}
    failed = {unit.source_unit_id for unit in units
              if unit.unit_kind == SourceUnitKind.PAGE and unit.ordinal in failed_pages}
    return coverage_of(document_id, unconfirmed_units(build, units, covered, items, assessed,
                                                      extra=unread | (sampled - streamed) | failed))


def run(ctx: JobContext) -> None:
    record = ctx.checkpoint()
    output, no_parser, fresh, reading = parser_output(ctx, record)
    ctx.checkpoint()
    if fresh == 0:
        # nothing new was read (the parser is still unusable, or every call failed): there is nothing to build, the
        # active generation stays as it is, and what the job read or failed stays in its progress
        ctx.finish({"unchanged": True, "no_parser": no_parser} if no_parser else {"unchanged": True})
        return
    models = ctx.runtime.stores.models
    generation = models.issue_generation(ctx.document_id)
    lease = models.generation_leases.acquire((ctx.document_id, generation), ctx.owner,
                                             ctx.runtime.settings.lease_ttl)
    if lease is None:
        raise RetryLater(make_error("INTERNAL_ERROR", "새 세대의 임대를 얻지 못했습니다."))
    record_generation_source(ctx.put_object, record.document, generation)
    options = BuildOptions(generation=generation, attempt_id=AttemptId(new_uuid7()), title=record.document.title,
                           validity=record.document.validity, effective_date=record.document.effective_date,
                           phase=ProcessingPhase.BASIC_PUBLISHED)
    build = build_or_fail(output, options)
    # the mode in force when the extraction starts (3.13 #51): `content` assesses the elements as they are built,
    # the other modes judge the sealed generation as one document version (`classify_document`)
    by_content = ctx.runtime.security.mode() == SecurityAssessmentMode.CONTENT
    assessing = (ctx.runtime.security.assessing(ctx.document_id, **_assessing_options(ctx, record, generation))
                 if by_content else None)
    datasets, checks = _build_datasets(ctx, record, output, generation, build, lease.fencing_token, assessing)
    if assessing is not None:
        _settled(ctx, assessing.close())
    if checks:
        build = replace_elements(build, output, options, [
            dataset_element(element, datasets[element.element_id],
                            check_items=table_check_items(checks[element.element_id]),
                            fragments=_fragments(build, element, datasets[element.element_id]))
            if element.element_id in checks else element
            for element in build.elements])
    models.write_generation(ctx.document_id, generation, fencing_token=lease.fencing_token,
                            elements=build.elements, relations=build.relations, source_units=build.source_units,
                            evidence_coverage=build.evidence_coverage, overview=build.overview,
                            model_version=build.model_version)
    ctx.checkpoint(approval_gate=False)  # a worker that lost the job lease does not seal a generation
    models.seal_generation(ctx.document_id, generation, lease.fencing_token)
    models.generation_leases.release((ctx.document_id, generation), lease.fencing_token)
    report = evaluate(build, ctx.runtime.settings.quality, output.source_text_recall)
    warnings = ([PARSER_UNAVAILABLE_WARNING] if no_parser else []) + list(report.warnings)
    if any(item.dataset.status == "failed" for item in datasets.values()):
        warnings.append(TABLE_DATASET_FAILED)  # those tables keep their grid; structured queries are unavailable
    # what the content records as not converted is said with the document's state too
    missed = Counter(element["_unconverted"] for element in output.elements if element.get("_unconverted"))
    warnings += [message.format(missed[item]) for item, message in UNCONVERTED_WARNINGS.items() if missed[item]]
    result = {"generation": generation, "element_count": len(build.elements),
              "quality_warnings": warnings, "missing_unit_ratio": report.missing_unit_ratio,
              "failed_region_ratio": report.failed_region_ratio, "source_text_recall": report.source_text_recall}
    if no_parser:
        result["parser_unavailable"] = no_parser
    result.update(reading or {})  # the page OCR in force and the models that read: the generation's provenance (2.4)
    ctx.checkpoint(approval_gate=False)
    # From the dataset build on no approval-gated checkpoint: an assessment result that needs approval leaves the
    # decision to the `publish` job, which waits for it.
    if report.held and ctx.payload.get("reprocess") is not None:
        # A reprocess does not take a published document back to review: the new generation is not published
        # and the active one stays (the job result records why). It is decided before the generation is assessed:
        # what is never published does not change the security state the published generation is under.
        ctx.finish(result | {"held_for_review": True})
        return
    content = load_local_content(ctx, record)
    if "source_reading" in content.notes:  # how a text source was read, and by what each was decided (unchanged source)
        result["source_reading"] = content.notes["source_reading"]
    if by_content:
        coverage = assess_generation(ctx, record, output, build, checks, generation, content)
        state, judged = None, None
    else:
        coverage, state, judged = classify_document(ctx, record, output, build, checks, generation, content)
    result["assessment_coverage"] = coverage.state
    if report.held:
        ctx.finish(result | {"held_for_review": True}, phase=ProcessingPhase.HELD_FOR_REVIEW,
                   expected={ProcessingPhase.EXTRACTING}, quality_warnings=warnings)
        return
    reprocess = {key: ctx.payload[key] for key in ("reprocess", "data_policy", "source_reading", "page_ocr",
                                                           "page_ocr_requested") if key in ctx.payload}
    publish = publish_after(ctx.document_id, ctx.record.job_id, generation, {
        "quality_warnings": warnings, "relations": bool(build.relations), "datasets": bool(datasets),
        "assessment_coverage": coverage.to_contract(),
        **({"assessment_id": judged} if judged and reprocess else {}), **reprocess}, priority=ctx.record.job.priority)
    if (state is not None and not reprocess
            and state.approval_state in (ApprovalState.PENDING, ApprovalState.REJECTED)):
        # 3.13 #51: the first pass waits for the decision in `assessing_security`; its `publish` job is not leased
        # before it (3.12 임대 조건) and publishes once the document is approved
        ctx.finish(result, phase=ProcessingPhase.ASSESSING_SECURITY, expected={ProcessingPhase.EXTRACTING},
                   next_jobs=[publish], quality_warnings=warnings)
        return
    ctx.finish(result, next_jobs=[publish])  # a reprocess's publish embeds under the same policy and reports its progress
