"""Cleanup of table datasets left by abandoned extraction attempts (design table-datasets §10.4).

Every extraction attempt builds into a new generation; an attempt that is not completed leaves its generation
`preparing`, never sealed or published, so no snapshot or citation can name it. Its datasets are removed — the
catalog first, then every object under its dataset prefix (which also catches files uploaded before a crash kept
them out of the catalog) — once the document has a newer generation and the generation is older than twice the
lease time. Generations that were sealed stay under the retention rules of 4.6.
"""
import logging
from datetime import datetime, timedelta

from indexer.datasets.build import generation_prefix
from indexer.ingestion.runtime import IngestionRuntime
from indexer.observability import log_event
from indexer.store.errors import StoreError

LOG = logging.getLogger("indexer.ingestion.datasets_cleanup")


def abandoned(runtime: IngestionRuntime, now: datetime) -> list[tuple[str, int]]:
    stores = runtime.stores
    if stores.table_datasets is None:
        return []
    found = []
    margin = runtime.settings.lease_ttl * 2
    known = set(stores.table_datasets.generations())
    for document_id in {document_id for document_id, _ in known}:
        # generations that left files but no catalog row (a crash between upload and registration)
        for key in stores.objects.list_keys(f"documents/{document_id}/datasets"):
            part = key.split("/")[3] if key.count("/") >= 4 else ""
            if part.isdigit():
                known.add((document_id, int(part)))
    for document_id, generation in sorted(known):
        record = stores.models.get_generation(document_id, generation)
        state = stores.models.generation_state(document_id)
        if record is None or record.status != "preparing" or state is None:
            continue
        if state.latest_generation > generation and record.created_at < now - margin:
            found.append((document_id, generation))
    return found


def cleanup_datasets(runtime: IngestionRuntime) -> int:
    """Remove the datasets of abandoned generations; returns how many generations were cleaned."""
    stores, cleaned = runtime.stores, 0
    for document_id, generation in abandoned(runtime, runtime.clock()):
        try:
            keys = set(stores.table_datasets.delete_generation(document_id, generation))
            keys |= set(stores.objects.list_keys(generation_prefix(document_id, generation)))
            for key in sorted(keys):
                stores.objects.delete(key)
        except StoreError:
            log_event(LOG, "datasets of a document generation were not cleaned", logging.ERROR, exc_info=True,
                      document_id=document_id, generation=generation)
            continue
        cleaned += 1
        log_event(LOG, "datasets of an abandoned generation removed", generation=generation, document_id=document_id,
                  objects=len(keys))
    return cleaned


CLEANUP_INTERVAL = timedelta(hours=1)
