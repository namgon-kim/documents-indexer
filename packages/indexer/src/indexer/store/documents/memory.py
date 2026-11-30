"""In-memory DocumentStore."""
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from indexer.contract.common import Actor, DocumentId, Generation
from indexer.contract.documents import Document
from indexer.contract.values import Continuation, Page
from indexer.store.base import (
    AccessPredicate,
    Clock,
    MemoryDatabase,
    cursor_binding,
    decode_cursor,
    encode_cursor,
    ensure_not_deleted,
    same_or_conflict,
    utc_now,
)
from indexer.store.documents.interface import (
    LIST_DOCUMENTS,
    DocumentMeta,
    DocumentRecord,
    extend_generations,
    normalize_tags,
    to_document,
)
from indexer.store.errors import store_error

DOCUMENTS = "documents.documents"
SECURITY_STATES = "security.states"  # read join: the security store's current-state rows
GENERATIONS = "documents.legacy_generations"


@dataclass(frozen=True)
class _Row:
    meta: DocumentMeta
    deleted_at: datetime | None = None
    meta_version: int = 1


class MemoryDocumentStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def _record(self, row: _Row) -> DocumentRecord:
        state = self._db.table(SECURITY_STATES).get(row.meta.document_id)
        if state is None:
            raise store_error("INTERNAL_ERROR", "document has no security state")
        return DocumentRecord(to_document(row.meta, state), row.deleted_at, row.meta_version)

    def create_document(self, meta: DocumentMeta) -> None:
        with self._db.transaction():
            meta = meta.model_copy(update={"tags": normalize_tags(meta.tags),
                                           "access_tags": normalize_tags(meta.access_tags)})
            existing = self._db.table(DOCUMENTS).get(meta.document_id)
            if same_or_conflict(existing and existing.meta, meta, "document"):
                return
            if meta.parent and meta.parent.document_id not in self._db.table(DOCUMENTS):
                raise store_error("DOCUMENT_NOT_FOUND", "parent document does not exist")
            self._db.table(DOCUMENTS)[meta.document_id] = _Row(meta)

    def get_document(self, document_id: DocumentId) -> DocumentRecord | None:
        with self._db.transaction():
            row = self._db.table(DOCUMENTS).get(document_id)
            return self._record(row) if row else None

    def list_documents(self, access: AccessPredicate, cursor: str | None = None, limit: int = 100, *,
                       conditions: Any, operation: str = LIST_DOCUMENTS) -> Page[Document]:
        binding = cursor_binding(operation, conditions)
        after = decode_cursor(cursor, binding)
        with self._db.transaction():
            items: list[Document] = []
            for document_id in sorted(self._db.table(DOCUMENTS)):
                row = self._db.table(DOCUMENTS)[document_id]
                if (after is not None and document_id <= after) or row.deleted_at is not None:
                    continue
                document = self._record(row).document
                if not access(document):
                    continue
                if len(items) == limit:
                    return Page(items=items, continuation=Continuation(
                        has_more=True, next_cursor=encode_cursor(items[-1].document_id, binding)), total_count=None)
                items.append(document)
            return Page(items=items, continuation=Continuation(has_more=False, next_cursor=None), total_count=None)

    def _change(self, document_id: DocumentId, **changes) -> DocumentRecord:
        with self._db.transaction():
            row = self._db.table(DOCUMENTS).get(document_id)
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            ensure_not_deleted(row.deleted_at)
            row = replace(row, meta=row.meta.model_copy(update=changes), meta_version=row.meta_version + 1)
            self._db.table(DOCUMENTS)[document_id] = row
            return self._record(row)

    def set_tags(self, document_id: DocumentId, tags: list[str], actor: Actor) -> DocumentRecord:
        return self._change(document_id, tags=normalize_tags(tags))

    def set_access_tags(self, document_id: DocumentId, access_tags: list[str], actor: Actor) -> DocumentRecord:
        return self._change(document_id, access_tags=normalize_tags(access_tags))

    def mark_deleted(self, document_id: DocumentId, actor: Actor) -> DocumentRecord:
        with self._db.transaction():
            row = self._db.table(DOCUMENTS).get(document_id)
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            if row.deleted_at is None:
                row = replace(row, deleted_at=self._clock(), meta_version=row.meta_version + 1)
                self._db.table(DOCUMENTS)[document_id] = row
            return self._record(row)

    def assign_legacy_generations(self, document_id: DocumentId, job_ids: Sequence[str]) -> dict[str, Generation]:
        with self._db.transaction():
            row = self._db.table(DOCUMENTS).get(document_id)
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            recorded = self._db.table(GENERATIONS).get(document_id, {})
            result = extend_generations(recorded, job_ids)
            if len(result) != len(recorded):
                ensure_not_deleted(row.deleted_at)
                self._db.table(GENERATIONS)[document_id] = dict(result)
            return result

    def max_generation(self, document_id: DocumentId) -> Generation | None:
        with self._db.transaction():
            return max(self._db.table(GENERATIONS).get(document_id, {}).values(), default=None)
