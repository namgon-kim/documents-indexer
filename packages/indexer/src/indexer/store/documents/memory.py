"""In-memory DocumentStore."""
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime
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
from indexer.store.jobs.memory import verify_fence

DOCUMENTS = "documents.documents"
SECURITY_STATES = "security.states"  # read join: the security store's current-state rows
PROCESSING = "documents.processing"
SOURCE_UNITS = "documents.source_units"
CHANGES = "documents.change_events"


@dataclass(frozen=True)
class _Row:
    meta: DocumentMeta
    deleted_at: datetime | None = None
    meta_version: int = 1


@dataclass(frozen=True)
class _Processing:
    state: DocumentProcessingState
    version: int = 1


class MemoryDocumentStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def _record(self, row: _Row) -> DocumentRecord:
        state = self._db.table(SECURITY_STATES).get(row.meta.document_id)
        if state is None:
            raise store_error("INTERNAL_ERROR", "document has no security state")
        return DocumentRecord(to_document(row.meta, state), row.deleted_at, row.meta_version)

    def create_document(self, meta: DocumentMeta) -> None:
        require_owner(meta)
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

    def set_language(self, document_id: DocumentId, language: str | None) -> DocumentRecord:
        current = self.get_document(document_id)
        if current is not None and current.deleted_at is None and current.document.language == language:
            return current
        return self._change(document_id, language=language)

    def set_page_ocr(self, document_id: DocumentId, page_ocr) -> DocumentRecord:
        return self._change(document_id, page_ocr=page_ocr)

    def set_source_reading(self, document_id: DocumentId, reading) -> DocumentRecord:
        return self._change(document_id, source_reading=reading)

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

    # --- processing state, source units, change events ---

    def _document(self, document_id: DocumentId) -> _Row:
        row = self._db.table(DOCUMENTS).get(document_id)
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        return row

    def _processing(self, document_id: DocumentId) -> _Processing:
        row = self._db.table(PROCESSING).get(document_id)
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document has no processing state")
        return row

    def create_processing_state(self, document_id: DocumentId) -> DocumentProcessingState:
        with self._db.transaction():
            self._document(document_id)
            row = self._db.table(PROCESSING).get(document_id)
            if row is None:
                row = _Processing(initial_processing(document_id, self._clock()))
                self._db.table(PROCESSING)[document_id] = row
            return row.state

    def get_processing_state(self, document_id: DocumentId, *, lock: bool = False) -> DocumentProcessingState | None:
        with self._db.transaction():
            row = self._db.table(PROCESSING).get(document_id)
            return row.state if row else None

    def transition(self, document_id: DocumentId, phase: ProcessingPhase, *, expected: Collection[ProcessingPhase],
                   fence: JobFence | None = None, failure: DocumentFailure | None = None,
                   quality_warnings: list[str] | None = None, exact: bool = False) -> DocumentProcessingState:
        with self._db.transaction():
            document, row = self._document(document_id), self._processing(document_id)
            if fence is not None:
                verify_fence(self._db, fence, self._clock())
            state = next_processing(row.state, phase, expected, document.deleted_at, self._clock(), failure,
                                    quality_warnings, exact)
            if state is None:
                return row.state
            self._db.table(PROCESSING)[document_id] = _Processing(state, row.version + 1)
            document_events.append_memory(self._db, document_id, "document.phase",
                                          document_events.phase_data(row.state, state), self._clock())
            return state

    def lock_for_change(self, document_id: DocumentId) -> None:
        """Memory transactions already run one at a time."""

    def set_pause(self, document_id: DocumentId, pause: ProcessingPause | None) -> DocumentProcessingState:
        with self._db.transaction():
            document, row = self._document(document_id), self._processing(document_id)
            state = paused_state(row.state, pause, document.deleted_at, self._clock())
            self._db.table(PROCESSING)[document_id] = _Processing(state, row.version + 1)
            return state

    def put_source_units(self, document_id: DocumentId, units: list[SourceUnit], fence: JobFence) -> None:
        units = check_source_units(document_id, units)
        with self._db.transaction():
            ensure_not_deleted(self._document(document_id).deleted_at)
            verify_fence(self._db, fence, self._clock())
            self._db.table(SOURCE_UNITS)[document_id] = tuple(units)

    def list_source_units(self, document_id: DocumentId) -> list[SourceUnit]:
        with self._db.transaction():
            return list(self._db.table(SOURCE_UNITS).get(document_id, ()))

    def record_change(self, event: DocumentChangeEvent) -> None:
        with self._db.transaction():
            self._document(event.document_id)
            events = self._db.table(CHANGES).setdefault(event.document_id, ())
            existing = next((item for item in events if item.event_id == event.event_id), None)
            if not same_or_conflict(existing, event, "change event"):
                self._db.table(CHANGES)[event.document_id] = (*events, event)
                processing = self._db.table(PROCESSING).get(event.document_id)
                paused = processing is not None and processing.state.pause is not None
                document_events.append_memory(self._db, event.document_id, "document.control",
                                              document_events.control_data(event.action, event.accepted, paused),
                                              self._clock())

    def list_changes(self, document_id: DocumentId) -> list[DocumentChangeEvent]:
        with self._db.transaction():
            return list(self._db.table(CHANGES).get(document_id, ()))

    def append_event(self, document_id: DocumentId, event: str, data: dict[str, Any]) -> None:
        with self._db.transaction():
            document_events.append_memory(self._db, document_id, event, data, self._clock())

    def list_events(self, document_id: DocumentId, after_event_id: int = 0) -> list[document_events.DocumentEvent]:
        return document_events.list_memory(self._db, document_id, after_event_id)

    def lock_source_hash(self, sha256: str) -> None:
        """The memory database serializes every transaction already."""

    def find_by_source_hash(self, sha256: str) -> list[DocumentRecord]:
        with self._db.transaction():
            return [self._record(row) for _, row in sorted(self._db.table(DOCUMENTS).items())
                    if row.meta.file.sha256 == sha256]
