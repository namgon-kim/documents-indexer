"""`extract` job: first-pass extraction, model construction and the quality gate (contract 3.1 `extracting`;
group 1 I-09 minimal gate, plan P-02 model build).

- Native and plain-text formats reuse the content the assessment read (`assess.load_local_content`). Page formats
  go through the layout route (`routes.layout`): the parser reads the pages in ranges, and each image a page draws
  (located by that local reading) is sent alone for OCR; a page the parser could not read keeps the local reading.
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
- The generation's content is assessed before it is published (#61, `assess_generation`): the check items of
  every element (a dataset table's row parts and caption included) and source unit label not assessed yet —
  content the layout parser or OCR read, a streamed sheet's rows. An original format's items were assessed at
  upload (the same model from the same content). A result that needs approval makes the `publish` job wait for
  the decision (3.12). Transient errors are retried by the job; its last attempt records the final failure.
- The generation's `assessment_coverage` is computed from its content after that assessment
  (`assess.unconfirmed_units`) and handed to `publish`, which records it with the publication.
- A reprocess (3.12) runs its model calls (extraction, assessment, embedding) under the requester's policy
  combined with the document's (`JobContext.processing_document`).
- Quality gate: a failed gate either holds the document for review (`held_for_review`, no publication) or
  publishes with `quality_warnings`, as the operator's policy says.
"""
import logging
from collections.abc import Mapping
from contextlib import contextmanager
from functools import partial

from indexer.contract.common import Actor, AttemptId
from indexer.contract.datasets import DatasetGeneration
from indexer.contract.enums import ElementType, RelationType
from indexer.contract.errors import make_error
from indexer.contract.ingestion import ProcessingPhase
from indexer.contract.model import TableExtension, TableFragment
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import Completeness, RowRange
from indexer.datasets.build import DatasetBuilder, StreamSource
from indexer.datasets.elements import dataset_element
from indexer.ingestion.failures import RetryLater
from indexer.ingestion.formats import NATIVE_FORMATS, PLAIN_TEXT_FORMATS
from indexer.ingestion.model_build import BuildOptions, replace_elements
from indexer.ingestion.parser_output import ParserOutput
from indexer.ingestion.quality import evaluate
from indexer.ingestion.routes.layout import PARSER_UNAVAILABLE_WARNING
from indexer.ingestion.scheduler.pipeline import publish_after
from indexer.ingestion.workers.assess import (
    build_or_fail,
    load_local_content,
    local_output,
    model_items,
    unconfirmed_units,
)
from indexer.ingestion.workers.context import JobContext
from indexer.ingestion.workers.inspect import specs_of
from indexer.ingestion.workers.layout_run import LayoutRun
from indexer.security import NOT_COMPLETED, AssessmentItem, coverage_of
from indexer.security.elements import (
    caption_item,
    element_cells,
    element_check_items,
    table_check_items,
    table_part_items,
)
from indexer.store.base import new_uuid7
from indexer.store.documents.interface import DocumentRecord
from indexer.tables.grid import merge_grids
from indexer.tables.sources import a1, grid_from_element, grid_from_xlsx_region

LOG = logging.getLogger("indexer.ingestion.extract")

TABLE_DATASET_FAILED = "table_dataset_failed"  # quality warning: a table's dataset could not be built


def parser_output(ctx: JobContext, record: DocumentRecord) -> tuple[ParserOutput, str | None]:
    """The first-pass input, and the gateway's cause when it was read without a parser."""
    document = record.document
    units = ctx.runtime.stores.documents.list_source_units(ctx.document_id)
    specs = specs_of(units)
    content = load_local_content(ctx, record)
    if document.format in NATIVE_FORMATS | PLAIN_TEXT_FORMATS:
        return local_output(ctx.document_id, document.format, content, units), None
    assembly, no_parser = LayoutRun(ctx, record, specs, content).run()
    return ParserOutput(ctx.document_id, document.format, assembly.provider or content.provider, assembly.elements,
                        page_count=sum(unit.unit_kind == SourceUnitKind.PAGE for unit in units),
                        failed_pages=frozenset(assembly.failed_pages), units=specs,
                        source_text_recall=assembly.text_recall,
                        incomplete_pages=frozenset(assembly.incomplete_pages)), no_parser


def _table_sources(ctx: JobContext, record: DocumentRecord, output: ParserOutput, build) -> dict:
    """element id → what its dataset is built from (design table-datasets §3.1): an XLSX region's typed cells,
    a streamed XLSX sheet, or the cells of the table element (every other format)."""
    from indexer.ingestion.datasets import region_confirmed

    regions = {(region.get("sheet"), f"{region.get('start')}:{region.get('end')}"): region
               for item in output.elements if isinstance(region := item.get("_xlsx_region"), Mapping)}
    origin = "source" if output.format in NATIVE_FORMATS | PLAIN_TEXT_FORMATS else "parser"
    sources = {}
    for element in build.elements:
        if element.element_type != ElementType.TABLE or element.extension is None:
            continue
        extension = TableExtension.model_validate(element.extension.data)
        if not extension.cells:
            continue
        location = element.source_locations[0] if element.source_locations else None
        region = regions.get((location.sheet_name, location.a1_range)) if location is not None else None
        if region is not None and isinstance(region.get("stream"), Mapping):
            sources[element.element_id] = _stream_source(ctx, record, region)
        elif region is not None:  # made when the table is built, so a failure is that table's alone
            sources[element.element_id] = partial(grid_from_xlsx_region, region,
                                                  header_confirmed=region_confirmed(region))
        else:
            sources[element.element_id] = partial(
                grid_from_element, extension, origin=origin, route="native" if origin == "source" else "layout",
                provider=output.provider, page=location.page_number if location else None)
    return _merge_continuations(build, sources)


def _continuation_chains(build) -> list[list[str]]:
    """Table elements linked by `CONTINUES` (a table split across pages: the later part continues the earlier),
    as chains from the first part."""
    previous = {relation.source.element_ref.element_id: relation.target.element_ref.element_id
                for relation in build.relations if relation.relation_type == RelationType.CONTINUES
                and relation.source.element_ref is not None and relation.target.element_ref is not None}
    following = {target: source for source, target in previous.items()}
    chains = []
    for head in sorted(set(previous.values()) - set(previous)):
        chain = [head]
        while chain[-1] in following and following[chain[-1]] not in chain:
            chain.append(following[chain[-1]])
        chains.append(chain)
    return chains


def _merge_continuations(build, sources: dict) -> dict:
    """A table split across pages becomes one dataset on its first part (design table-datasets §4); the other
    parts keep their grid elements."""
    for chain in _continuation_chains(build):
        if not all(isinstance(sources.get(element_id), partial) for element_id in chain):
            continue
        parts = [sources[element_id] for element_id in chain]

        def merged(parts=parts):
            grids = [part() for part in parts]
            return merge_grids([(grid, grid.cells[0].source.get("page") if grid.cells else None) for grid in grids])

        sources[chain[0]] = merged
        for element_id in chain[1:]:
            sources.pop(element_id)
    return sources


def _fragments(build, element, built) -> list | None:
    """The fragments of a merged table's first element: one per part, in rows of the merged grid."""
    chain = next((chain for chain in _continuation_chains(build) if chain[0] == element.element_id), None)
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

    @contextmanager
    def rows():
        with ctx.source_file(record) as path, WorkbookStream(path) as book:
            yield book.iter_data_rows(data_sheet_from_json(sheet))

    headers = {a1(cell["address"])[1]: cell for cell in region.get("cells") or () if cell.get("address")}
    return StreamSource(sheet=region["sheet"], header_row=sheet["header_row"], left=sheet["left"],
                        right=sheet["left"] + width - 1, headers=headers, row_count=sheet["row_count"], rows=rows,
                        caption=region.get("title_text"))


def _build_datasets(ctx: JobContext, record: DocumentRecord, output: ParserOutput, generation, build,
                    fencing_token: int) -> tuple[dict, dict[str, list[AssessmentItem]]]:
    """Every table element → a dataset under the generation lease (design table-datasets §6.4); the generation's
    summary is recorded last, so its publication can check that each table has a ready or failed dataset. Also
    the check items of each ready dataset's whole content (`_dataset_check_items`), by element id."""
    store = ctx.runtime.stores.table_datasets
    if store is None:
        return {}, {}
    sources = _table_sources(ctx, record, output, build)
    builder = DatasetBuilder(ctx.runtime.stores.objects, store, checkpoint=ctx.checkpoint)
    by_id = {element.element_id: element for element in build.elements}
    chains = {chain[0]: chain for chain in _continuation_chains(build)}
    built, checks = {}, {}
    for element_id, source in sources.items():
        element = by_id[element_id]
        built[element_id] = builder.build(ctx.document_id, generation, element_id, element.source_locations[0],
                                          source, fencing_token)
        dataset = built[element_id].dataset
        LOG.info("dataset %s of document %s %s: %s rows x %s columns (%s, %s)", dataset.dataset_id,
                 ctx.document_id, dataset.status, dataset.row_count, dataset.column_count, dataset.shape,
                 dataset.structure_state)
        if dataset.status == "ready":
            # a table merged across pages: its other parts left `sources` when they were merged into this one
            chain = chains.get(element_id, [element_id])
            parts = chain if all(part not in sources for part in chain[1:]) else [element_id]
            checks[element_id] = _dataset_check_items(element, [by_id[part] for part in parts], source, dataset)
        ctx.checkpoint()
    ready = sum(1 for item in built.values() if item.dataset.status == "ready")
    if ready < len(built):
        LOG.warning("document %s: %s of %s table datasets failed", ctx.document_id, len(built) - ready, len(built))
    store.record_generation(DatasetGeneration(document_id=ctx.document_id, generation=generation,
                                              table_count=len(built), ready_count=ready,
                                              failed_count=len(built) - ready), fencing_token)
    return built, checks


def _dataset_check_items(element, parts: list, source, dataset) -> list[AssessmentItem]:
    """The check items of a dataset table's whole content (`security.elements`, recorded as
    `TableExtension.check_items`): the row parts of the cells it was built from — each part element's own cells
    (the same items as their upload assessment), or a streamed sheet's rows read again from the source — and its
    caption."""
    location = element.source_locations[0]
    if isinstance(source, StreamSource):
        items = table_part_items(location, _stream_cells(source))
    else:
        items = [item for part in parts for item in table_part_items(
            part.source_locations[0], element_cells(TableExtension.model_validate(part.extension.data)))]
    if dataset.caption:
        items.append(caption_item(location, dataset.caption))
    return items


def _stream_cells(source: StreamSource):
    """(grid row, grid column, shown text) of a streamed sheet: its header row (row 0) and every data row, as the
    dataset's cells layer numbers them."""
    def shown(record) -> str:
        return "" if record is None or record.get("hidden_merged") else str(record.get("display_text") or "")

    columns = range(source.left, source.right + 1)
    for index, col in enumerate(columns):
        if text := shown(source.headers.get(col)):
            yield 0, index, text
    with source.rows() as rows:
        for sheet_row, _, cells in rows:
            for index, col in enumerate(columns):
                if text := shown(cells.get(col)):
                    yield sheet_row - source.header_row, index, text


def assess_generation(ctx: JobContext, record: DocumentRecord, output: ParserOutput, build, checks: dict,
                      generation) -> Completeness:
    """Assess what the generation will provide and is not assessed yet (module doc), then its coverage."""
    security = ctx.runtime.security
    units = ctx.runtime.stores.documents.list_source_units(ctx.document_id)
    # a dataset table's items with their content (`checks`); its stored element holds their hashes only
    elements = [item for element in build.elements
                for item in (checks[element.element_id] if element.element_id in checks
                             else element_check_items(element))]
    items, covered = model_items(elements, units)
    requested = ctx.payload.get("requested_by")
    retry = ctx.runtime.settings.retry
    last_attempt = retry.next_available_at(ctx.record.job.attempt_count, ctx.runtime.clock()) is None
    reprocess = ctx.payload.get("reprocess") is not None
    # the first pass is part of the upload assessment (3.13: its target names no generation); a reprocess names
    # the generation it assesses
    outcome = security.assess(
        ctx.document_id, items, trigger="reprocess" if reprocess else "upload",
        requested_by=Actor.model_validate(requested) if requested else record.document.owner,
        request_policy=ctx.request_policy, generation=generation if reprocess else None,
        defer_transient=not last_attempt)
    # the document was deleted or the write lost its assessment lease
    if {"withheld", "unavailable"} & set(outcome.statuses):
        ctx.document()
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "보안 판별 기록이 반영되지 않았습니다."))
    if NOT_COMPLETED & set(outcome.statuses):  # another caller still runs the same items
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "같은 범위의 보안 판별이 진행 중입니다."))
    # A unit stays unconfirmed once it was: a reader that found nothing there (or only text) is no proof that
    # nothing else is there (a page without a text layer, an image). Pages the parser failed are added.
    state = security.state(ctx.document_id)
    previous = (state.assessment_coverage.unconfirmed_ranges or []) if state is not None else []
    kept = {unit_id for source_range in previous for unit_id in source_range.source_unit_ids or ()}
    failed = {unit.source_unit_id for unit in units
              if unit.unit_kind == SourceUnitKind.PAGE and unit.ordinal in output.failed_pages}
    unconfirmed = unconfirmed_units(build, units, covered, items, security.assessed(ctx.document_id, items),
                                    extra=kept | failed)
    return coverage_of(ctx.document_id, unconfirmed)


def run(ctx: JobContext) -> None:
    record = ctx.checkpoint()
    output, no_parser = parser_output(ctx, record)
    ctx.checkpoint()
    models = ctx.runtime.stores.models
    generation = models.issue_generation(ctx.document_id)
    lease = models.generation_leases.acquire((ctx.document_id, generation), ctx.owner,
                                             ctx.runtime.settings.lease_ttl)
    if lease is None:
        raise RetryLater(make_error("INTERNAL_ERROR", "새 세대의 임대를 얻지 못했습니다."))
    options = BuildOptions(generation=generation, attempt_id=AttemptId(new_uuid7()), title=record.document.title,
                           validity=record.document.validity, effective_date=record.document.effective_date,
                           phase=ProcessingPhase.BASIC_PUBLISHED)
    build = build_or_fail(output, options)
    datasets, checks = _build_datasets(ctx, record, output, generation, build, lease.fencing_token)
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
    ctx.checkpoint()  # a worker that lost the job lease does not seal a generation
    models.seal_generation(ctx.document_id, generation, lease.fencing_token)
    models.generation_leases.release((ctx.document_id, generation), lease.fencing_token)
    report = evaluate(build, ctx.runtime.settings.quality, output.source_text_recall)
    warnings = ([PARSER_UNAVAILABLE_WARNING] if no_parser else []) + list(report.warnings)
    if any(item.dataset.status == "failed" for item in datasets.values()):
        warnings.append(TABLE_DATASET_FAILED)  # those tables keep their grid; structured queries are unavailable
    result = {"generation": generation, "element_count": len(build.elements),
              "quality_warnings": warnings, "missing_unit_ratio": report.missing_unit_ratio,
              "failed_region_ratio": report.failed_region_ratio, "source_text_recall": report.source_text_recall}
    if no_parser:
        result["parser_unavailable"] = no_parser
    ctx.checkpoint()
    # From here on no approval-gated checkpoint: an assessment result that needs approval leaves the decision to the
    # `publish` job, which waits for it.
    coverage = assess_generation(ctx, record, output, build, checks, generation)
    result["assessment_coverage"] = coverage.state
    if report.held and ctx.payload.get("reprocess") is not None:
        # A reprocess does not take a published document back to review: the new generation is not published
        # and the active one stays (the job result records why).
        ctx.finish(result | {"held_for_review": True})
        return
    if report.held:
        ctx.finish(result | {"held_for_review": True}, phase=ProcessingPhase.HELD_FOR_REVIEW,
                   expected={ProcessingPhase.EXTRACTING}, quality_warnings=warnings)
        return
    reprocess = {key: ctx.payload[key] for key in ("reprocess", "data_policy") if key in ctx.payload}
    ctx.finish(result, next_jobs=[publish_after(ctx.document_id, ctx.record.job_id, generation, {
        "quality_warnings": warnings, "relations": bool(build.relations), "datasets": bool(datasets),
        "assessment_coverage": coverage.to_contract(), **reprocess}, priority=ctx.record.job.priority)])  # a reprocess's publish embeds under the same policy and reports its progress
