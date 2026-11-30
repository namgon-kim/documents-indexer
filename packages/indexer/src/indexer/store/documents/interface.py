"""DocumentStore (contract 4.5) for stage 1-A document metadata (plan F-03).

1-A scope: owner, collection, tags, access tags, data policy, retention, parent and `deleted_at`, with the
document's current security state joined in from the security store's table. Source units, processing state
and change events (`list_source_units`, `get_processing_state`, `record_change`) come with their stages;
document content stays in the legacy `artifact_store` during 1-A.
"""
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from pydantic import model_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import Actor, CollectionId, ConversationId, DataPolicy, DocumentId, Generation
from indexer.contract.documents import (
    Document,
    DocumentFormat,
    DocumentParent,
    DocumentRetention,
    SourceFile,
    Validity,
)
from indexer.contract.ingestion import DocumentSecurityState
from indexer.contract.model_refs import ModelSelection
from indexer.contract.placeholders import CategorySegment
from indexer.contract.values import Page
from indexer.store.base import AccessPredicate
from indexer.store.errors import store_error

MAX_TAG_LENGTH = 64


class DocumentMeta(ContractModel):
    """`Document` (2.4) without `security`: what the creation operation stores.

    `owner` is null only for migrated documents whose uploader cannot be confirmed (2.4); new uploads are
    rejected by the ingestion service before they reach the store.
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
    owner: Actor | None
    model_selection: ModelSelection | None = None
    created_at: datetime
    retention: DocumentRetention
    conversation_id: ConversationId | None = None

    @model_validator(mode="after")
    def _owner_is_user(self):
        if self.owner is not None and self.owner.actor_type != "user":
            raise ValueError("document owner must be the uploading user (contract 2.4)")
        return self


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


def extend_generations(recorded: Mapping[str, int], job_ids: Sequence[str]) -> dict[str, Generation]:
    """Plan F-07: keep recorded numbers and give unseen jobs the next numbers after the recorded maximum, in
    the given (creation) order. Never renumbers, so deleting or retrying a job leaves every number in place."""
    result = {job_id: Generation(number) for job_id, number in recorded.items()}
    following = max(result.values(), default=0)
    for job_id in job_ids:
        if job_id not in result:
            following += 1
            result[job_id] = Generation(following)
    return result


class DocumentStore(Protocol):
    def create_document(self, meta: DocumentMeta) -> None:
        """Creation operation (plan F-03). Use `store.registration.register_document`, which also creates
        the initial security state in the same transaction."""

    def get_document(self, document_id: DocumentId) -> DocumentRecord | None:
        """Deleted documents are returned with `deleted_at` set; callers judge access with `indexer.access`."""

    def list_documents(self, access: AccessPredicate, cursor: str | None = None, limit: int = 100, *,
                       conditions: Any) -> Page[Document]:
        """Non-deleted documents that `access` accepts, in `document_id` order. `total_count` is null.

        `conditions` is what `access` was built from (the `AccessFilter` or the requester's
        `access_fingerprint`, plus any filter); the cursor is bound to it (`CURSOR_INVALID`, contract 1.9)."""

    def set_tags(self, document_id: DocumentId, tags: list[str], actor: Actor) -> DocumentRecord: ...

    def set_access_tags(self, document_id: DocumentId, access_tags: list[str], actor: Actor) -> DocumentRecord:
        """Stores the tags; whether the change is allowed (4.9, processing documents) is the caller's check."""

    def mark_deleted(self, document_id: DocumentId, actor: Actor) -> DocumentRecord:
        """First step of deletion (4.6): record `deleted_at`. Idempotent."""

    def assign_legacy_generations(self, document_id: DocumentId, job_ids: Sequence[str]) -> dict[str, Generation]:
        """Legacy job → generation numbers (plan F-07; use `element_types.identity.legacy_generations`).

        Returns every recorded number of the document. New numbers follow `extend_generations` and are not
        given to a deleted document (`DOCUMENT_NOT_FOUND`); reading the recorded numbers is always allowed."""

    def max_generation(self, document_id: DocumentId) -> Generation | None:
        """Highest recorded generation; a new publication generation starts after it (plan F-07)."""
