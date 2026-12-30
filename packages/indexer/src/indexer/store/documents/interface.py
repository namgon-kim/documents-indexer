"""DocumentStore (contract 4.5; plan F-03 documents.*).

- Metadata: owner, collection, tags, access tags, data policy, retention, parent and `deleted_at`, with the
  document's current security state joined in from the security store's table.
- Processing state (3.1): created `uploaded` with the document (`registration.register_document`). Phase
  changes are compare-and-set on the phases the caller expects (`PHASE_MISMATCH`, an internal signal); worker
  changes carry the job fence (`STALE_WORKER`) and, except for the deletion phases, are refused for a deleted
  document. The pause is a separate field (3.1, 3.14).
- Source units (3.2) of the pre-inspection, written by the `inspect` job with its fence.
- Change events (3.14 `DocumentChangeEvent`): appended, accepted and rejected requests alike.
- Progress events (10.3 `document.*`): appended with the change they report (`store.document_events`).
- Duplicate candidates: documents with the same source hash, read under the hash's serialization boundary
  (`lock_source_hash`) so a duplicate check and the registration that follows it do not race (plan F-03).
Document content is not stored here.
"""
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from pydantic import model_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import Actor, CollectionId, ConversationId, DataPolicy, DocumentId
from indexer.contract.documents import (
    Document,
    DocumentFormat,
    DocumentParent,
    DocumentRetention,
    PageOcr,
    SourceFile,
    SourceReading,
    Validity,
)
from indexer.contract.ingestion import (
    DocumentFailure,
    DocumentProcessingState,
    DocumentSecurityState,
    ProcessingPause,
    ProcessingPhase,
)
from indexer.contract.jobs import DocumentChangeEvent
from indexer.contract.model_refs import ModelSelection
from indexer.contract.placeholders import CategorySegment
from indexer.contract.regions import SourceUnit
from indexer.contract.review import RefinementSelection
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import Page
from indexer.store.base import AccessPredicate, ensure_not_deleted
from indexer.store.document_events import DocumentEvent
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence

MAX_TAG_LENGTH = 64


class DocumentMeta(ContractModel):
    """`Document` (2.4) without `security`: what the creation operation stores.

    `owner` is the uploading user (the request actor) with the role at upload time; it is always present.
    """
    document_id: DocumentId
    collection_id: CollectionId
    tags: list[str]
    title: str | None
    file: SourceFile
    format: DocumentFormat
    parent: DocumentParent | None = None
    category_segments: list[CategorySegment] | None
    validity: Validity
    effective_date: date | None
    language: str | None
    access_tags: list[str]
    data_policy: DataPolicy
    owner: Actor
    model_selection: ModelSelection | None = None
    source_reading: SourceReading | None = None
    page_ocr: PageOcr | None = None
    refinement: RefinementSelection | None = None
    created_at: datetime
    retention: DocumentRetention
    conversation_id: ConversationId | None = None

    @model_validator(mode="after")
    def _owner_is_user(self):
        if self.owner.actor_type != "user":
            raise ValueError("document owner must be the uploading user (contract 2.4)")
        return self


def require_owner(meta: DocumentMeta) -> None:
    """Creation check: every document has its uploading user as owner (contract 2.4). Also covers copies made
    without validation (`model_copy`)."""
    owner = meta.owner
    if owner is None or owner.actor_type != "user" or not owner.user_id or owner.role is None:
        raise store_error("INVALID_REQUEST", "document owner must be the uploading user (contract 2.4)")


def to_document(meta: DocumentMeta, security: DocumentSecurityState, **changes) -> Document:
    values = {name: getattr(meta, name) for name in meta.model_fields_set} | changes
    return Document(**values, security=security)


@dataclass(frozen=True)
class DocumentRecord:
    """A stored document with the values access judgment 1 needs besides the contract fields."""
    document: Document
    deleted_at: datetime | None
    meta_version: int


def normalize_tags(tags: list[str]) -> list[str]:
    """Contract 2.4: 1–64 chars after trimming and NFC normalization, no duplicates (first one kept)."""
    result: list[str] = []
    for tag in tags:
        value = unicodedata.normalize("NFC", tag.strip())
        if not 1 <= len(value) <= MAX_TAG_LENGTH:
            raise store_error("INVALID_REQUEST", "tags must be 1-64 characters")
        if value not in result:
            result.append(value)
    return result


LIST_DOCUMENTS = "documents.list_documents"


class DocumentStore(Protocol):
    def create_document(self, meta: DocumentMeta) -> None:
        """Creation operation (plan F-03). Use `store.registration.register_document`, which also creates
        the initial security state in the same transaction. `INVALID_REQUEST` without a user owner."""

    def get_document(self, document_id: DocumentId) -> DocumentRecord | None:
        """Deleted documents are returned with `deleted_at` set; callers judge access with `indexer.access`."""

    def list_documents(self, access: AccessPredicate, cursor: str | None = None, limit: int = 100, *,
                       conditions: Any) -> Page[Document]:
        """Non-deleted documents that `access` accepts, in `document_id` order. `total_count` is null.

        `conditions` is what `access` was built from (the `AccessFilter` or the requester's
        `access_fingerprint`, plus any filter); the cursor is bound to it (`CURSOR_INVALID`, contract 1.9)."""

    def set_tags(self, document_id: DocumentId, tags: list[str], actor: Actor) -> DocumentRecord: ...

    def set_refinement(self, document_id: DocumentId, refinement: RefinementSelection | None) -> DocumentRecord:
        """Replace the review stages the document asks for (3.16)."""
        ...

    def set_page_ocr(self, document_id: DocumentId, page_ocr: PageOcr | None) -> DocumentRecord:
        """Replace what was declared about the OCR of the page reading (contract 2.4 `page_ocr`; None: nothing declared)."""
        ...

    def set_source_reading(self, document_id: DocumentId, reading: SourceReading | None) -> DocumentRecord:
        """Replace what the uploader declared about how the source is read (contract 2.4 `source_reading`; None: nothing
        declared). It changes how the same file is read: the caller sets it only where the document is read again
        (a retry of a failed document, the publication of a reprocess)."""

    def set_language(self, document_id: DocumentId, language: str | None) -> DocumentRecord:
        """The main language of the generation that is being published (`Document.language`, #58), as its
        overview call told it (None when it did not): written in the publication's own transaction, so the document
        and the generation it serves agree."""
        ...

    def set_access_tags(self, document_id: DocumentId, access_tags: list[str], actor: Actor) -> DocumentRecord:
        """Stores the tags; whether the change is allowed (4.9, processing documents) is the caller's check."""

    def mark_deleted(self, document_id: DocumentId, actor: Actor) -> DocumentRecord:
        """First step of deletion (4.6): record `deleted_at`. Idempotent."""

    def create_processing_state(self, document_id: DocumentId) -> DocumentProcessingState:
        """`uploaded` state created with the document (idempotent); called by `register_document`."""

    def get_processing_state(self, document_id: DocumentId, *, lock: bool = False) -> DocumentProcessingState | None:
        """`lock` (inside the caller's transaction): hold the processing row until the transaction ends, so a
        pause or resume (`set_pause`) waits for what the caller writes from the state it read."""

    def transition(self, document_id: DocumentId, phase: ProcessingPhase, *, expected: Collection[ProcessingPhase],
                   fence: JobFence | None = None, failure: DocumentFailure | None = None,
                   quality_warnings: list[str] | None = None, exact: bool = False) -> DocumentProcessingState:
        """Move to `phase` from one of `expected` (no-op when already there, except that other
        `quality_warnings` replace the warnings). `failure` is required for `failed` and cleared otherwise;
        `quality_warnings` replaces the warnings when given. `exact` (a user request, not a worker retry): being
        in `phase` already is no success unless it is one of `expected` (`PHASE_MISMATCH`)."""

    def lock_for_change(self, document_id: DocumentId) -> None:
        """Inside the caller's transaction, before any other lock on the document: lock the document row
        (`FOR UPDATE`), its processing row and its security state, in the stores' lock order (document row,
        processing row, security state, job rows). A user request then decides on the state it read, and it and
        the end of a job (which writes these rows after job rows are locked) run alone against every other
        writer of the document. A missing document is no error."""

    def set_pause(self, document_id: DocumentId, pause: ProcessingPause | None) -> DocumentProcessingState: ...

    def put_source_units(self, document_id: DocumentId, units: list[SourceUnit], fence: JobFence) -> None:
        """Pre-inspection source units (complete list, 3.2); the same list again is a no-op, another list
        replaces it only while the document is being inspected again (retry)."""

    def list_source_units(self, document_id: DocumentId) -> list[SourceUnit]:
        """In (unit kind, ordinal) order."""

    def record_change(self, event: DocumentChangeEvent) -> None: ...

    def append_event(self, document_id: DocumentId, event: str, data: dict[str, Any]) -> None:
        """Append a progress event that no document row change carries (`document.reprocess`: the job progress
        of a reprocess while the document's own state stays `basic_published`)."""

    def list_events(self, document_id: DocumentId, after_event_id: int = 0) -> list[DocumentEvent]:
        """Progress events after `after_event_id` in id order (contract 10.3; appended by the state changes,
        `store.document_events`)."""

    def lock_source_hash(self, sha256: str) -> None:
        """Serialize duplicate check and registration of one source hash until the transaction ends."""

    def find_by_source_hash(self, sha256: str) -> list[DocumentRecord]:
        """Registered documents with this source hash (deleted ones included; callers filter with `access`)."""


def initial_processing(document_id: DocumentId, now: datetime) -> DocumentProcessingState:
    return DocumentProcessingState(document_id=document_id, phase=ProcessingPhase.UPLOADED, refinement_progress=None,
                                   region_status_counts={}, quality_warnings=[], pause=None, updated_at=now)


DELETION_PHASES = frozenset({ProcessingPhase.DELETING, ProcessingPhase.DELETED})


def next_processing(state: DocumentProcessingState, phase: ProcessingPhase, expected: Collection[ProcessingPhase],
                    deleted_at: datetime | None, now: datetime, failure: DocumentFailure | None,
                    quality_warnings: list[str] | None, exact: bool = False) -> DocumentProcessingState | None:
    """Shared phase-change rule; None when the state is already `phase` (a worker's idempotent retry) with the
    same warnings. Already in `phase` with other `quality_warnings` given, only the warnings are replaced. With
    `exact` (user requests) the current phase must be one of `expected`."""
    phase = ProcessingPhase(phase)
    if phase not in DELETION_PHASES:
        ensure_not_deleted(deleted_at)
    if exact and state.phase not in set(expected):
        raise store_error("PHASE_MISMATCH", f"document is {state.phase}, not one of the expected phases")
    if state.phase == phase and (phase != ProcessingPhase.FAILED or failure is None or state.failure == failure):
        if quality_warnings is None or list(quality_warnings) == state.quality_warnings:
            return None
        return DocumentProcessingState.model_validate(
            dict(state) | {"quality_warnings": list(quality_warnings), "updated_at": now})
    if state.phase not in set(expected):
        raise store_error("PHASE_MISMATCH", f"document is {state.phase}, not one of the expected phases")
    if (phase == ProcessingPhase.FAILED) != (failure is not None):
        raise store_error("INVALID_REQUEST", "a failure goes with the failed phase only")
    values = dict(state) | {"phase": phase, "failure": failure, "updated_at": now}
    if quality_warnings is not None:
        values["quality_warnings"] = list(quality_warnings)
    return DocumentProcessingState.model_validate(values)


def paused_state(state: DocumentProcessingState, pause: ProcessingPause | None, deleted_at: datetime | None,
                 now: datetime) -> DocumentProcessingState:
    ensure_not_deleted(deleted_at)
    return DocumentProcessingState.model_validate(dict(state) | {"pause": pause, "updated_at": now})


def unit_order(unit: SourceUnit) -> tuple[int, int]:
    return list(SourceUnitKind).index(unit.unit_kind), unit.ordinal


def check_source_units(document_id: DocumentId, units: list[SourceUnit]) -> list[SourceUnit]:
    if any(unit.document_id != document_id for unit in units):
        raise store_error("INVALID_REQUEST", "source unit belongs to another document")
    ids = [unit.source_unit_id for unit in units]
    if len(set(ids)) != len(ids) or len({(unit.unit_kind, unit.ordinal) for unit in units}) != len(units):
        raise store_error("INVALID_REQUEST", "a source unit appears twice")
    return sorted(units, key=unit_order)
