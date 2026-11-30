"""PostgreSQL DocumentStore (schema `documents`; reads `security.states` for `Document.security`)."""
from collections.abc import Sequence
from typing import Any

from indexer.contract.common import Actor, DocumentId, Generation
from indexer.contract.documents import Document
from indexer.contract.values import Continuation, Page
from indexer.store.base import (
    AccessPredicate,
    Clock,
    cursor_binding,
    decode_cursor,
    encode_cursor,
    ensure_not_deleted,
    same_or_conflict,
    utc_now,
)
from indexer.store.db import Database, jsonb
from indexer.store.documents.interface import (
    LIST_DOCUMENTS,
    DocumentMeta,
    DocumentRecord,
    extend_generations,
    normalize_tags,
    to_document,
)
from indexer.store.errors import store_error
from indexer.store.security.postgres import read_state

_BATCH = 200


def _meta(row: dict, tags: list[str], access_tags: list[str]) -> DocumentMeta:
    values = {
        "document_id": row["document_id"], "collection_id": row["collection_id"], "tags": tags,
        "title": row["title"],
        "file": {"file_name": row["file_name"], "media_type": row["media_type"], "size_bytes": row["size_bytes"],
                 "sha256": row["source_sha256"], "object_key": row["source_object_key"]},
        "format": row["format"], "category_segments": row["category_segments"], "validity": row["validity"],
        "effective_date": row["effective_date"], "language": row["language"], "access_tags": access_tags,
        "data_policy": row["data_policy"],
        "owner": ({"actor_type": "user", "user_id": row["owner_user_id"], "role": row["owner_role"]}
                  if row["owner_user_id"] is not None else None),
        "created_at": row["created_at"],
        "retention": {"retention_expires_at": row["retention_expires_at"], "legal_hold": row["legal_hold"]},
    }
    if row["parent_document_id"] is not None:
        values["parent"] = {"document_id": row["parent_document_id"], "attachment_path": row["attachment_path"]}
    if row["model_selection"] is not None:
        values["model_selection"] = row["model_selection"]
    if row["conversation_id"] is not None:
        values["conversation_id"] = row["conversation_id"]
    return DocumentMeta.model_validate(values)


class PostgresDocumentStore:
    def __init__(self, db: Database, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def _tags(self, conn, table: str, document_id: str) -> list[str]:
        rows = self._db.all(conn, f"SELECT tag FROM {{documents}}.{table} WHERE document_id = %s ORDER BY position",
                            (document_id,))
        return [row["tag"] for row in rows]

    def _write_tags(self, conn, table: str, document_id: str, tags: list[str]) -> None:
        self._db.run(conn, f"DELETE FROM {{documents}}.{table} WHERE document_id = %s", (document_id,))
        for position, tag in enumerate(tags):
            self._db.run(conn, f"INSERT INTO {{documents}}.{table} (document_id, tag, position) VALUES (%s, %s, %s)",
                         (document_id, tag, position))

    def _record(self, conn, row: dict) -> DocumentRecord:
        meta = _meta(row, self._tags(conn, "tags", row["document_id"]),
                     self._tags(conn, "access_tags", row["document_id"]))
        state = read_state(self._db, conn, row["document_id"])
        if state is None:
            raise store_error("INTERNAL_ERROR", "document has no security state")
        return DocumentRecord(to_document(meta, state), row["deleted_at"], row["meta_version"])

    def _row(self, conn, document_id: str, *, lock: str = "") -> dict | None:
        return self._db.one(conn, f"SELECT * FROM {{documents}}.documents WHERE document_id = %s {lock}",
                            (document_id,))

    def create_document(self, meta: DocumentMeta) -> None:
        meta = meta.model_copy(update={"tags": normalize_tags(meta.tags),
                                       "access_tags": normalize_tags(meta.access_tags)})
        with self._db.transaction() as conn:
            if self._row(conn, meta.document_id) is not None:
                self._same_document(conn, meta)
                return
            if meta.parent and self._row(conn, meta.parent.document_id) is None:
                raise store_error("DOCUMENT_NOT_FOUND", "parent document does not exist")
            owner = meta.owner
            inserted = self._db.run(conn, """INSERT INTO {documents}.documents (document_id, collection_id, parent_document_id,
                attachment_path, owner_user_id, owner_role, title, file_name, media_type, size_bytes, source_sha256,
                source_object_key, format, category_segments, validity, effective_date, language, data_policy,
                model_selection, conversation_id, retention_expires_at, legal_hold, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (document_id) DO NOTHING""",
                         (meta.document_id, meta.collection_id, meta.parent and meta.parent.document_id,
                          jsonb(meta.parent and meta.parent.attachment_path), owner and owner.user_id,
                          owner and owner.role and owner.role.value, meta.title, meta.file.file_name,
                          meta.file.media_type, meta.file.size_bytes, meta.file.sha256, meta.file.object_key,
                          meta.format.value, jsonb(meta.category_segments), meta.validity.value, meta.effective_date,
                          meta.language, jsonb(meta.data_policy.to_contract()),
                          jsonb(meta.to_contract().get("model_selection")), meta.conversation_id,
                          meta.retention.retention_expires_at, meta.retention.legal_hold, meta.created_at))
            if not inserted:  # a concurrent first insert won: same metadata is the same document, else conflict
                self._same_document(conn, meta)
                return
            self._write_tags(conn, "tags", meta.document_id, meta.tags)
            self._write_tags(conn, "access_tags", meta.document_id, meta.access_tags)

    def _same_document(self, conn, meta: DocumentMeta) -> None:
        existing = self._row(conn, meta.document_id)
        same_or_conflict(_meta(existing, self._tags(conn, "tags", meta.document_id),
                               self._tags(conn, "access_tags", meta.document_id)), meta, "document")

    def get_document(self, document_id: DocumentId) -> DocumentRecord | None:
        with self._db.transaction() as conn:
            row = self._row(conn, document_id)
            return self._record(conn, row) if row else None

    def list_documents(self, access: AccessPredicate, cursor: str | None = None, limit: int = 100, *,
                       conditions: Any, operation: str = LIST_DOCUMENTS) -> Page[Document]:
        binding = cursor_binding(operation, conditions)
        after = decode_cursor(cursor, binding) or ""
        items: list[Document] = []
        with self._db.transaction() as conn:
            while True:
                rows = self._db.all(conn, """SELECT * FROM {documents}.documents
                    WHERE deleted_at IS NULL AND document_id > %s ORDER BY document_id LIMIT %s""", (after, _BATCH))
                for row in rows:
                    document = self._record(conn, row).document
                    if not access(document):
                        continue
                    if len(items) == limit:
                        return Page(items=items, continuation=Continuation(
                            has_more=True, next_cursor=encode_cursor(items[-1].document_id, binding)), total_count=None)
                    items.append(document)
                if len(rows) < _BATCH:
                    return Page(items=items, continuation=Continuation(has_more=False, next_cursor=None),
                                total_count=None)
                after = rows[-1]["document_id"]

    def _change(self, document_id: DocumentId, table: str, tags: list[str]) -> DocumentRecord:
        tags = normalize_tags(tags)
        with self._db.transaction() as conn:
            row = self._row(conn, document_id, lock="FOR UPDATE")
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            ensure_not_deleted(row["deleted_at"])
            self._write_tags(conn, table, document_id, tags)
            self._db.run(conn, "UPDATE {documents}.documents SET meta_version = meta_version + 1 "
                               "WHERE document_id = %s", (document_id,))
            return self._record(conn, self._row(conn, document_id))

    def set_tags(self, document_id: DocumentId, tags: list[str], actor: Actor) -> DocumentRecord:
        return self._change(document_id, "tags", tags)

    def set_access_tags(self, document_id: DocumentId, access_tags: list[str], actor: Actor) -> DocumentRecord:
        return self._change(document_id, "access_tags", access_tags)

    def mark_deleted(self, document_id: DocumentId, actor: Actor) -> DocumentRecord:
        with self._db.transaction() as conn:
            row = self._row(conn, document_id, lock="FOR UPDATE")
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            if row["deleted_at"] is None:
                self._db.run(conn, """UPDATE {documents}.documents SET deleted_at = %s, meta_version = meta_version + 1
                    WHERE document_id = %s""", (self._clock(), document_id))
            return self._record(conn, self._row(conn, document_id))

    def assign_legacy_generations(self, document_id: DocumentId, job_ids: Sequence[str]) -> dict[str, Generation]:
        with self._db.transaction() as conn:
            # The document row lock serializes numbering of the same document.
            row = self._row(conn, document_id, lock="FOR UPDATE")
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            recorded = {item["job_id"]: item["generation"] for item in self._db.all(
                conn, "SELECT job_id, generation FROM {documents}.legacy_generations WHERE document_id = %s",
                (document_id,))}
            result = extend_generations(recorded, job_ids)
            added = [(job_id, number) for job_id, number in result.items() if job_id not in recorded]
            if added:
                ensure_not_deleted(row["deleted_at"])
            for job_id, number in added:
                self._db.run(conn, """INSERT INTO {documents}.legacy_generations (document_id, job_id, generation)
                    VALUES (%s, %s, %s)""", (document_id, job_id, number))
            return result

    def max_generation(self, document_id: DocumentId) -> Generation | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, "SELECT MAX(generation) AS generation FROM {documents}.legacy_generations "
                                     "WHERE document_id = %s", (document_id,))
            return row["generation"]
