"""`delete_document` job: the cleanup steps of document deletion (contract 4.6, 3.14 `cancel`).

The control service already recorded `deleted_at` (hidden from every read), moved the phase to `deleting` and
cancelled the document's jobs (revoking running leases). This job aborts the publications still in preparation,
removes the document's search entries (lexical, vectors), representations and memberships, its table dataset
catalog and its objects (source, local content, raw outputs, dataset files), and ends in `deleted`. A document under
legal hold keeps its objects and stays `deleting` (4.6: cleanup is held, reads stay blocked). Generation rows and
the active manifest are kept for retention (4.6); reads already exclude the document through `deleted_at`.
"""
from indexer.contract.ingestion import ProcessingPhase
from indexer.ingestion.runtime import document_prefix
from indexer.ingestion.workers.context import JobContext
from indexer.store.publication.interface import ABORTABLE


def run(ctx: JobContext) -> None:
    stores = ctx.runtime.stores
    stores.jobs.renew(ctx.fence, ctx.runtime.settings.lease_ttl)
    record = stores.documents.get_document(ctx.document_id)
    aborted = 0
    for manifest in stores.publication.list_for_document(ctx.document_id):
        if manifest.status in ABORTABLE:
            stores.publication.abort(manifest.publication_id, ctx.fence)
            aborted += 1
    if record is not None and record.document.retention.legal_hold:
        ctx.finish({"aborted_publications": aborted, "legal_hold": True})
        return
    if stores.indexes is not None:  # search entries, then the representations and memberships (4.6)
        stores.indexes.remove_document(ctx.document_id)
        stores.publication.remove_document(ctx.document_id)
    if stores.table_datasets is not None:  # the dataset catalog goes with its Parquet objects (table-datasets §10.5)
        stores.table_datasets.delete_document(ctx.document_id)
    keys = stores.objects.list_keys(document_prefix(ctx.document_id))
    for key in keys:
        stores.objects.delete(key)
    ctx.finish({"aborted_publications": aborted, "deleted_objects": len(keys)}, phase=ProcessingPhase.DELETED,
               expected={ProcessingPhase.DELETING})
