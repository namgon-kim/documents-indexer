"""PostgreSQL DocumentStore (schema `documents`; reads `security.states` for `Document.security`).

Row lock order of every transaction that writes a document: document row, processing row, security state, job
rows. A lock is never strengthened after a later one is taken, so a transaction that will write the document row
(a user request, the end of a job) takes all three rows `FOR UPDATE` first (`lock_for_change`). A processing
change alone takes the document row `FOR SHARE` (deletion check), the processing row `FOR UPDATE`, then the job
row of the fence (`FOR SHARE`).
"""
from collections.abc import Collection
from typing import Any

from indexer.contract.common import Actor, DocumentId
from indexer.contract.documents import Document
from indexer.contract.ingestion import (
    DocumentFailure,
    DocumentProcessingState,
    ProcessingPause,
    ProcessingPhase,
)
from indexer.contract.jobs import DocumentChangeEvent
from indexer.contract.regions import SourceUnit
from indexer.contract.values import Continuation, Page
from indexer.store import document_events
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
    check_source_units,
    initial_processing,
    next_processing,
    normalize_tags,
    paused_state,
    require_owner,
    to_document,
)
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence
from indexer.store.jobs.postgres import verify_fence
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
        "owner": {"actor_type": "user", "user_id": row["owner_user_id"], "role": row["owner_role"]},
        "created_at": row["created_at"],
        "retention": {"retention_expires_at": row["retention_expires_at"], "legal_hold": row["legal_hold"]},
    }
    if row["parent_document_id"] is not None:
        values["parent"] = {"document_id": row["parent_document_id"], "attachment_path": row["attachment_path"]}
    if row["model_selection"] is not None:
        values["model_selection"] = row["model_selection"]
    if row["source_reading"] is not None:
        values["source_reading"] = row["source_reading"]
    if row["page_ocr"] is not None:
        values["page_ocr"] = row["page_ocr"]
    if row["refinement"] is not None:
        values["refinement"] = row["refinement"]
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
        require_owner(meta)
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
                model_selection, source_reading, page_ocr, refinement, conversation_id, retention_expires_at, legal_hold, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s)
                ON CONFLICT (document_id) DO NOTHING""",
                         (meta.document_id, meta.collection_id, meta.parent and meta.parent.document_id,
                          jsonb(meta.parent and meta.parent.attachment_path), owner.user_id,
                          owner.role.value, meta.title, meta.file.file_name,
                          meta.file.media_type, meta.file.size_bytes, meta.file.sha256, meta.file.object_key,
                          meta.format.value, jsonb(meta.category_segments), meta.validity.value, meta.effective_date,
                          meta.language, jsonb(meta.data_policy.to_contract()),
                          jsonb(meta.to_contract().get("model_selection")),
                          jsonb(meta.to_contract().get("source_reading")),
                          jsonb(meta.to_contract().get("page_ocr")),
                          jsonb(meta.to_contract().get("refinement")), meta.conversation_id,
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

    def set_language(self, document_id: DocumentId, language: str | None) -> DocumentRecord:
        with self._db.transaction() as conn:
            row = self._row(conn, document_id, lock="FOR UPDATE")
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            ensure_not_deleted(row["deleted_at"])
            if row["language"] == language:
                return self._record(conn, row)
            self._db.run(conn, "UPDATE {documents}.documents SET language = %s, meta_version = meta_version + 1 "
                               "WHERE document_id = %s", (language, document_id))
            return self._record(conn, self._row(conn, document_id))

    def set_refinement(self, document_id: DocumentId, refinement) -> DocumentRecord:
        with self._db.transaction() as conn:
            row = self._row(conn, document_id, lock="FOR UPDATE")
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            ensure_not_deleted(row["deleted_at"])
            self._db.run(conn, "UPDATE {documents}.documents SET refinement = %s, meta_version = meta_version + 1 "
                               "WHERE document_id = %s",
                         (jsonb(refinement.to_contract() if refinement is not None else None), document_id))
            return self._record(conn, self._row(conn, document_id))

    def set_page_ocr(self, document_id: DocumentId, page_ocr) -> DocumentRecord:
        with self._db.transaction() as conn:
            row = self._row(conn, document_id, lock="FOR UPDATE")
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            ensure_not_deleted(row["deleted_at"])
            self._db.run(conn, "UPDATE {documents}.documents SET page_ocr = %s, meta_version = meta_version + 1 "
                               "WHERE document_id = %s",
                         (jsonb(page_ocr.to_contract() if page_ocr is not None else None), document_id))
            return self._record(conn, self._row(conn, document_id))

    def set_source_reading(self, document_id: DocumentId, reading) -> DocumentRecord:
        with self._db.transaction() as conn:
            row = self._row(conn, document_id, lock="FOR UPDATE")
            if row is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            ensure_not_deleted(row["deleted_at"])
            self._db.run(conn, "UPDATE {documents}.documents SET source_reading = %s, meta_version = meta_version + 1 "
                               "WHERE document_id = %s",
                         (jsonb(reading.to_contract() if reading is not None else None), document_id))
            return self._record(conn, self._row(conn, document_id))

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

    # --- processing state, source units, change events ---

    def _live(self, conn, document_id: DocumentId) -> dict:
        row = self._db.one(conn, "SELECT deleted_at FROM {documents}.documents WHERE document_id = %s FOR SHARE",
                           (document_id,))
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        return row

    def _processing(self, conn, document_id: DocumentId, lock: str = "") -> dict:
        row = self._db.one(conn, f"SELECT record, state_version FROM {{documents}}.processing WHERE document_id = %s "
                                 f"{lock}", (document_id,))
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document has no processing state")
        return row

    def _save_processing(self, conn, state: DocumentProcessingState, version: int) -> None:
        self._db.run(conn, """UPDATE {documents}.processing SET phase = %s, paused = %s, record = %s,
            state_version = %s WHERE document_id = %s""",
                     (state.phase.value, state.pause is not None, jsonb(state.to_contract()), version,
                      state.document_id))

    def create_processing_state(self, document_id: DocumentId) -> DocumentProcessingState:
        with self._db.transaction() as conn:
            self._live(conn, document_id)
            state = initial_processing(document_id, self._clock())
            self._db.run(conn, """INSERT INTO {documents}.processing (document_id, phase, paused, record, state_version)
                VALUES (%s, %s, false, %s, 1) ON CONFLICT (document_id) DO NOTHING""",
                         (document_id, state.phase.value, jsonb(state.to_contract())))
            return DocumentProcessingState.model_validate(self._processing(conn, document_id)["record"])

    def get_processing_state(self, document_id: DocumentId, *, lock: bool = False) -> DocumentProcessingState | None:
        with self._db.transaction() as conn:
            if lock:  # the lock order of a processing change: document row, then processing row
                self._db.one(conn, "SELECT 1 FROM {documents}.documents WHERE document_id = %s FOR SHARE",
                             (document_id,))
            row = self._db.one(conn, "SELECT record FROM {documents}.processing WHERE document_id = %s"
                               + (" FOR UPDATE" if lock else ""), (document_id,))
            return DocumentProcessingState.model_validate(row["record"]) if row else None

    def transition(self, document_id: DocumentId, phase: ProcessingPhase, *, expected: Collection[ProcessingPhase],
                   fence: JobFence | None = None, failure: DocumentFailure | None = None,
                   quality_warnings: list[str] | None = None, exact: bool = False) -> DocumentProcessingState:
        with self._db.transaction() as conn:
            document = self._live(conn, document_id)
            row = self._processing(conn, document_id, "FOR UPDATE")
            if fence is not None:
                verify_fence(self._db, conn, fence, self._clock())
            current = DocumentProcessingState.model_validate(row["record"])
            state = next_processing(current, phase, expected, document["deleted_at"], self._clock(), failure,
                                    quality_warnings, exact)
            if state is None:
                return current
            self._save_processing(conn, state, row["state_version"] + 1)
            document_events.append_postgres(self._db, conn, document_id, "document.phase",
                                            document_events.phase_data(current, state), self._clock())
            return state

    def lock_for_change(self, document_id: DocumentId) -> None:
        with self._db.transaction() as conn:
            self._db.one(conn, "SELECT 1 FROM {documents}.documents WHERE document_id = %s FOR UPDATE", (document_id,))
            self._db.one(conn, "SELECT 1 FROM {documents}.processing WHERE document_id = %s FOR UPDATE",
                         (document_id,))
            read_state(self._db, conn, document_id, lock="FOR UPDATE")

    def set_pause(self, document_id: DocumentId, pause: ProcessingPause | None) -> DocumentProcessingState:
        with self._db.transaction() as conn:
            document = self._live(conn, document_id)
            row = self._processing(conn, document_id, "FOR UPDATE")
            state = paused_state(DocumentProcessingState.model_validate(row["record"]), pause, document["deleted_at"],
                                 self._clock())
            self._save_processing(conn, state, row["state_version"] + 1)
            return state

    def put_source_units(self, document_id: DocumentId, units: list[SourceUnit], fence: JobFence) -> None:
        units = check_source_units(document_id, units)
        with self._db.transaction() as conn:
            ensure_not_deleted(self._live(conn, document_id)["deleted_at"])
            self._processing(conn, document_id, "FOR UPDATE")
            verify_fence(self._db, conn, fence, self._clock())
            self._db.run(conn, "DELETE FROM {documents}.source_units WHERE document_id = %s", (document_id,))
            for unit in units:
                self._db.run(conn, """INSERT INTO {documents}.source_units (document_id, source_unit_id, unit_kind,
                    ordinal, record) VALUES (%s, %s, %s, %s, %s)""",
                             (document_id, unit.source_unit_id, unit.unit_kind.value, unit.ordinal,
                              jsonb(unit.to_contract())))

    def list_source_units(self, document_id: DocumentId) -> list[SourceUnit]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, "SELECT record FROM {documents}.source_units WHERE document_id = %s",
                                (document_id,))
            return check_source_units(document_id, [SourceUnit.model_validate(row["record"]) for row in rows])

    def record_change(self, event: DocumentChangeEvent) -> None:
        with self._db.transaction() as conn:
            if self._row(conn, event.document_id) is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
            inserted = self._db.run(conn, """INSERT INTO {documents}.change_events (document_id, event_id, record,
                requested_at) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                                    (event.document_id, event.event_id, jsonb(event.to_contract()),
                                     event.requested_at))
            if not inserted:
                row = self._db.one(conn, """SELECT record FROM {documents}.change_events
                    WHERE document_id = %s AND event_id = %s""", (event.document_id, event.event_id))
                same_or_conflict(DocumentChangeEvent.model_validate(row["record"]), event, "change event")
                return
            processing = self._db.one(conn, "SELECT paused FROM {documents}.processing WHERE document_id = %s",
                                      (event.document_id,))
            document_events.append_postgres(
                self._db, conn, event.document_id, "document.control",
                document_events.control_data(event.action, event.accepted, bool(processing and processing["paused"])),
                self._clock())

    def append_event(self, document_id: DocumentId, event: str, data: dict[str, Any]) -> None:
        with self._db.transaction() as conn:
            document_events.append_postgres(self._db, conn, document_id, event, data, self._clock())

    def list_events(self, document_id: DocumentId, after_event_id: int = 0) -> list[document_events.DocumentEvent]:
        return document_events.list_postgres(self._db, document_id, after_event_id)

    def lock_source_hash(self, sha256: str) -> None:
        with self._db.transaction() as conn:
            self._db.run(conn, "SELECT pg_advisory_xact_lock(hashtextextended(%s, 4502002))", (sha256,))

    def find_by_source_hash(self, sha256: str) -> list[DocumentRecord]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT * FROM {documents}.documents WHERE source_sha256 = %s
                ORDER BY document_id""", (sha256,))
            return [self._record(conn, row) for row in rows]
