"""1-A `LegacySnapshot` (plan F-08, contract 4.4 `ReadSnapshot`).

At run start `capture_legacy_snapshot` fixes, under the index search lock,
- the active legacy index version (the `IndexPublisher` manifest of the pointer `index_name`);
- the upper bound of the accessible target set: documents passing `access.can_access` with the request
  context and requested scope at that moment (contract 4.4 접근 기준, 4.9 검색 범위);
- the embedding spaces chosen for the run (resolved by the caller through the model registry, F-06),
and stores the record by `snapshot_id` (`store.publication`).

Every later read re-judges deletion and security state with current values (`readable_document_ids`,
`can_read`): judgments 1, 3, 4, 5 and the front-end scope part of 2 use the current document, while the
requested scope stays as fixed at capture (contract 4.4 우선 규칙). Newly allowed documents are never added,
and documents the run already excluded stay excluded (`run_excluded`).

Index retention: `IndexPublisher.cleanup_orphans` deletes only new-format builds outside every active
pointer's history. A pinned version was active at capture and each later activation records its predecessor
(`previous_version`), so the pinned folder stays in that history and is not cleaned up. Legacy manifests
without `publication_schema` are never cleaned up. `pinned_manifest` reads the pinned folder to the end of the
run even after a newer version is activated. Removal of old versions, when retention is introduced, must
also keep `LegacySnapshotStore.referenced_index_versions` (group 2 confirms the retention rule).
"""
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from datetime import datetime
from typing import Any

from indexer.access import DocumentFacts, can_access, narrow_requested_scope
from indexer.contract.access import AccessFilterRequested
from indexer.contract.common import DocumentId, RequestContext, SnapshotId
from indexer.contract.publication import EmbeddingSpace, ReadSnapshot
from indexer.store.base import Clock, new_uuid7, utc_now
from indexer.store.documents.interface import DocumentStore
from indexer.store.publication.interface import LegacySnapshotRecord, LegacySnapshotStore

_SNAPSHOT_SCAN = {"purpose": "legacy_snapshot_capture"}


def _current_facts(documents: DocumentStore, document_ids: Iterable[DocumentId]) -> dict[DocumentId, DocumentFacts]:
    """Current values of the documents and their parents (deleted ones included with `deleted_at`)."""
    facts: dict[DocumentId, DocumentFacts] = {}
    pending = list(document_ids)
    while pending:
        document_id = pending.pop()
        if document_id in facts:
            continue
        record = documents.get_document(document_id)
        if record is None:
            continue
        facts[document_id] = DocumentFacts(document=record.document, deleted_at=record.deleted_at)
        if record.document.parent is not None:
            pending.append(record.document.parent.document_id)
    return facts


def _all_document_ids(documents: DocumentStore) -> list[DocumentId]:
    ids: list[DocumentId] = []
    cursor = None
    while True:
        page = documents.list_documents(lambda document: True, cursor, 500, conditions=_SNAPSHOT_SCAN)
        ids.extend(document.document_id for document in page.items)
        if not page.continuation.has_more:
            return ids
        cursor = page.continuation.next_cursor


def capture_legacy_snapshot(publisher: Any, documents: DocumentStore, snapshots: LegacySnapshotStore,
                            context: RequestContext, embedding_spaces: Iterable[EmbeddingSpace], *,
                            requested: AccessFilterRequested | None = None, expires_at: datetime | None = None,
                            clock: Clock = utc_now) -> LegacySnapshotRecord:
    """`capture_snapshot(request_context, embedding_model_ids)` of contract 4.5 for the legacy index."""
    lock = getattr(publisher, "search_lock", None)
    with lock if lock is not None else nullcontext():
        manifest = publisher.active()
        facts = _current_facts(documents, _all_document_ids(documents))
        upper = narrow_requested_scope(context, requested or AccessFilterRequested(), facts.values(), facts)
        record = LegacySnapshotRecord(
            snapshot=ReadSnapshot(snapshot_id=SnapshotId(new_uuid7()), captured_at=clock(), request_context=context,
                                  embedding_spaces=list(embedding_spaces), expires_at=expires_at),
            index_name=publisher.active_name, index_version=manifest["version"] if manifest else None,
            upper_bound_document_ids=sorted(upper))
    snapshots.save_legacy_snapshot(record)
    return record


def load_legacy_snapshot(snapshots: LegacySnapshotStore, snapshot_id: SnapshotId) -> LegacySnapshotRecord | None:
    return snapshots.get_legacy_snapshot(snapshot_id)


def readable_document_ids(record: LegacySnapshotRecord, documents: DocumentStore, *,
                          run_excluded: Iterable[DocumentId] = ()) -> list[DocumentId]:
    """Documents of the snapshot that may be read now: inside the fixed upper bound, not excluded during the
    run, and passing `can_access` with current values (deletion and security state first, contract 4.4)."""
    excluded = set(run_excluded)
    candidates = [document_id for document_id in record.upper_bound_document_ids if document_id not in excluded]
    facts = _current_facts(documents, candidates)
    context = record.snapshot.request_context
    return [document_id for document_id in candidates if document_id in facts
            and can_access(context, None, facts[document_id], _parent(facts[document_id], facts))]


def can_read(record: LegacySnapshotRecord, documents: DocumentStore, document_id: DocumentId, *,
             run_excluded: Iterable[DocumentId] = ()) -> bool:
    if document_id not in record.upper_bound_document_ids or document_id in set(run_excluded):
        return False
    facts = _current_facts(documents, [document_id])
    return document_id in facts and can_access(record.snapshot.request_context, None, facts[document_id],
                                               _parent(facts[document_id], facts))


def _parent(facts: DocumentFacts, known: Mapping[DocumentId, DocumentFacts]) -> DocumentFacts | None:
    link = facts.document.parent
    return known.get(link.document_id) if link is not None else None


def pinned_manifest(record: LegacySnapshotRecord, publisher: Any) -> dict | None:
    """The manifest of the pinned version, read to the end of the run (None: no index at capture)."""
    if record.index_version is None or publisher.active_name != record.index_name:
        return None
    return publisher.get_version(record.index_version)
