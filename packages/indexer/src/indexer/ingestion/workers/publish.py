"""`publish` job: basic publication of one generation (contract 4.1, 4.2; group 1 I-10 basic publish part).

prepare → index (`search.indexing.IndexWriter`: representations, the required lexical channel and one optional
dense channel per embedding space, all non-visible while `preparing`) → mark_ready (components and the required
channel verified against what is stored) → checkpoint → in one transaction: phase `basic_published` and `commit`
(compare-and-set on the base generation, approval/deletion/pause re-checked at the store's write boundary).
A retried job finds its representations, records and points and does not embed again.

- `SECURITY_APPROVAL_REQUIRED`: the manifest stays `ready` and the job waits in the queue (no lease until the
  decision, 3.12). `DOCUMENT_PAUSED`: the job is parked `paused`.
- Recovery (4.2 작업 복구): a job that stopped after its commit finds its manifest `active` and finishes; another
  active publication is `GENERATION_MISMATCH`, never success.
"""
from indexer.contract.ingestion import ProcessingPhase
from indexer.contract.jobs import JobStatus
from indexer.contract.publication import PublicationComponents, PublicationStatus
from indexer.ingestion.failures import JobStopped
from indexer.ingestion.workers.context import JobContext
from indexer.search.indexing import IndexWriter
from indexer.store.errors import StoreError

PUBLISHING_FROM = frozenset({ProcessingPhase.EXTRACTING, ProcessingPhase.HELD_FOR_REVIEW,
                             ProcessingPhase.BASIC_PUBLISHED})
_STOPS = {"SECURITY_APPROVAL_REQUIRED": JobStatus.QUEUED, "DOCUMENT_PAUSED": JobStatus.PAUSED}


def run(ctx: JobContext) -> None:
    ctx.checkpoint()
    stores = ctx.runtime.stores
    generation = ctx.record.job.expected_generation
    components = PublicationComponents(elements=True, datasets=bool(ctx.payload.get("datasets")), entities=False,
                                       relations=bool(ctx.payload.get("relations")), evidence_coverage=True,
                                       capabilities=True, lineage=False)
    manifest = stores.publication.prepare(ctx.document_id, generation, components, ctx.fence)
    if manifest.status == PublicationStatus.PREPARING and stores.indexes is not None:
        writer = IndexWriter(stores.publication, stores.models, stores.indexes, ctx.runtime.gateway,
                             ctx.runtime.clock, checkpoint=ctx.checkpoint)
        manifest = writer.index(manifest, ctx.processing_document(ctx.document()), ctx.fence)
        ctx.checkpoint()
    if manifest.status != PublicationStatus.ACTIVE:
        manifest = stores.publication.mark_ready(manifest.publication_id, ctx.fence)
        ctx.checkpoint()
    warnings = list(ctx.payload.get("quality_warnings", []))
    try:
        with stores.db.transaction():
            stores.documents.transition(ctx.document_id, ProcessingPhase.BASIC_PUBLISHED, expected=PUBLISHING_FROM,
                                        fence=ctx.fence, quality_warnings=warnings)
            committed = stores.publication.commit(ctx.document_id, manifest.publication_id,
                                                  manifest.base_generation, ctx.fence)
            stores.jobs.complete(ctx.fence, {"publication_id": committed.publication_id,
                                             "generation": committed.generation})
    except StoreError as error:
        if error.code in _STOPS:
            raise JobStopped(_STOPS[error.code]) from error
        raise
