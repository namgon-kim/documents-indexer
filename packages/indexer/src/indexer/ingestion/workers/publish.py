"""`publish` job: basic publication of one generation (contract 4.1, 4.2; group 1 I-10 basic publish part).

prepare → index (`search.indexing.IndexWriter`: representations, the required lexical channel and one optional
dense channel per embedding space, all non-visible while `preparing`) → mark_ready (components and the required
channel verified against what is stored) → checkpoint → in one transaction: phase `basic_published`, the
generation's `assessment_coverage` (computed by `extract`) and `commit` (compare-and-set on the base generation,
approval/deletion/pause re-checked at the store's write boundary).
A retried job finds its representations, records and points and does not embed again.

- `SECURITY_APPROVAL_REQUIRED`: the manifest stays `ready` and the job waits in the queue (no lease until the
  decision, 3.12). `DOCUMENT_PAUSED`: the job is parked `paused`.
- Recovery (4.2 작업 복구): a job that stopped after its commit finds its manifest `active` and finishes; another
  active publication is `GENERATION_MISMATCH`, never success.
"""
from indexer.contract.capabilities import RepresentationKind
from indexer.contract.documents import PageOcr, SourceReading
from indexer.contract.ingestion import ProcessingPhase
from indexer.contract.jobs import JobStatus
from indexer.contract.publication import PublicationComponents, PublicationStatus
from indexer.contract.values import Completeness
from indexer.ingestion.failures import JobStopped
from indexer.ingestion.table_preview import table_previews
from indexer.ingestion.workers.context import JobContext
from indexer.search.indexing import IndexWriter
from indexer.search.overview import OverviewAnalysis, agreed
from indexer.store.errors import StoreError

# `assessing_security`: a first pass approved after its extraction (3.13 #51)
PUBLISHING_FROM = frozenset({ProcessingPhase.EXTRACTING, ProcessingPhase.ASSESSING_SECURITY,
                             ProcessingPhase.HELD_FOR_REVIEW, ProcessingPhase.BASIC_PUBLISHED})
_STOPS = {"SECURITY_APPROVAL_REQUIRED": JobStatus.QUEUED, "DOCUMENT_PAUSED": JobStatus.PAUSED}


def run(ctx: JobContext) -> None:
    ctx.checkpoint()
    stores = ctx.runtime.stores
    generation = ctx.record.job.expected_generation
    components = PublicationComponents(elements=True, datasets=bool(ctx.payload.get("datasets")), relations=bool(ctx.payload.get("relations")),
                                       evidence_coverage=True,
                                       capabilities=True, lineage=False)
    manifest = stores.publication.prepare(ctx.document_id, generation, components, ctx.fence)
    if manifest.status == PublicationStatus.PREPARING and stores.indexes is not None:
        # the overview reads a table as its header and first rows, never its search summary (2.10 #51)
        writer = IndexWriter(stores.publication, stores.models, stores.indexes, ctx.runtime.gateway,
                             ctx.runtime.clock, checkpoint=ctx.checkpoint,
                             table_texts=lambda elements: table_previews(stores, elements).texts())
        manifest = writer.index(manifest, ctx.processing_document(ctx.document()), ctx.fence)
        ctx.checkpoint()
    if manifest.status != PublicationStatus.ACTIVE:
        manifest = stores.publication.mark_ready(manifest.publication_id, ctx.fence)
        ctx.checkpoint()
    warnings = list(ctx.payload.get("quality_warnings", []))
    coverage = ctx.payload.get("assessment_coverage")
    try:
        with ctx.ending():  # the job's end: a skipped document's re-assessment is registered here (3.13 #51)
            stores.documents.transition(ctx.document_id, ProcessingPhase.BASIC_PUBLISHED, expected=PUBLISHING_FROM,
                                        fence=ctx.fence, quality_warnings=warnings)
            if coverage is not None:  # the coverage of the generation this publication makes (`extract`)
                ctx.runtime.security.set_coverage(ctx.document_id, Completeness.model_validate(coverage), ctx.fence,
                                                  ctx.payload.get("assessment_id"))
            # what the overview call of this publication said of the document is the generation's and the document's
            # in the publication's transaction (a reprocess that is not published changes neither)
            overviews = {item.representation_id for item in stores.publication.representations_of_kinds(
                manifest.publication_id, [RepresentationKind.DOCUMENT_OVERVIEW.value])}
            analysis = agreed(OverviewAnalysis(member.language, member.semantic_type)
                              for member in stores.publication.list_memberships(manifest.publication_id)
                              if member.representation_id in overviews)
            stores.models.complete_overview(ctx.document_id, generation, analysis.semantic_type)
            stores.documents.set_language(ctx.document_id, analysis.language)
            if "source_reading" in ctx.payload:  # the reading this reprocess read the source with becomes the document's
                declared = ctx.payload["source_reading"]  # only when its generation is published: a reprocess that
                stores.documents.set_source_reading(  # fails leaves the declaration and the generation as they were
                    ctx.document_id, SourceReading.model_validate(declared) if declared else None)
            if "page_ocr" in ctx.payload:  # likewise the OCR of the page reading
                stores.documents.set_page_ocr(ctx.document_id, PageOcr.model_validate(ctx.payload["page_ocr"])
                                              if ctx.payload["page_ocr"] else None)
            committed = stores.publication.commit(ctx.document_id, manifest.publication_id,
                                                  manifest.base_generation, ctx.fence)
            stores.jobs.complete(ctx.fence, {"publication_id": committed.publication_id,
                                             "generation": committed.generation})
    except StoreError as error:
        if error.code in _STOPS:
            raise JobStopped(_STOPS[error.code]) from error
        raise
