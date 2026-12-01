"""PublicationStore for the basic publication (contract 4.1, 4.2, 4.5; plan P-07 scope of this branch).

- `prepare` opens the manifest of a sealed or preparing generation (`preparing`, one per document generation,
  idempotent) with `base_generation` = the active generation at that moment.
- `mark_ready` verifies the declared components against what the model store actually holds (4.2 준비 완료
  조건): the generation is sealed (elements, relations and the overview with capabilities were written before
  sealing) and every source unit of the generation has evidence coverage. Required channels must be `ready`;
  search channels come with the indexing step, so a basic publication declares none.
- `commit` is compare-and-set on the active generation and idempotent: committing the active publication again
  succeeds. Right before it, deletion (`DOCUMENT_NOT_FOUND`), the pause (`DOCUMENT_PAUSED`, internal) and the
  approval state (`SECURITY_APPROVAL_REQUIRED`: the manifest stays `ready`) are checked in the same transaction.
  The previous active manifest becomes `superseded`. There is no external index to wait for, so `committing`
  is never observable here.
- `abort` ends a `preparing`/`ready` manifest (document deletion, 4.6).
Every write carries the job fence (`STALE_WORKER`).
"""
from datetime import datetime
from typing import Protocol

from indexer.contract.common import DocumentId, Generation, PublicationId
from indexer.contract.ingestion import ApprovalState
from indexer.contract.model import ModelVersion
from indexer.contract.publication import (
    DocumentGenerationState,
    PublicationComponents,
    PublicationManifest,
    PublicationStatus,
)
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence

PUBLISHABLE = frozenset({ApprovalState.NOT_REQUIRED, ApprovalState.APPROVED})
ABORTABLE = frozenset({PublicationStatus.PREPARING, PublicationStatus.READY})


def new_manifest(publication_id: PublicationId, document_id: DocumentId, generation: Generation,
                 base_generation: Generation | None, model_version: ModelVersion, components: PublicationComponents,
                 now: datetime) -> PublicationManifest:
    return PublicationManifest(
        publication_id=publication_id, document_id=document_id, generation=generation,
        base_generation=base_generation, model_version=model_version, embedding_spaces=[], components=components,
        representation_count=0, channels=[], status=PublicationStatus.PREPARING, created_at=now)


def with_status(manifest: PublicationManifest, status: PublicationStatus, now: datetime) -> PublicationManifest:
    changes: dict = {"status": status}
    if status == PublicationStatus.ACTIVE:
        changes["activated_at"] = now
    elif status == PublicationStatus.SUPERSEDED:
        changes["superseded_at"] = now
    return PublicationManifest.model_validate(dict(manifest) | changes)


def check_ready(manifest: PublicationManifest, *, sealed: bool, units_without_coverage: int) -> None:
    """4.2 준비 완료 조건 over the stored results."""
    if manifest.status == PublicationStatus.READY:
        return
    if manifest.status != PublicationStatus.PREPARING:
        raise store_error("PUBLICATION_NOT_READY", f"the publication is {manifest.status}")
    components = manifest.components
    if not sealed and (components.elements or components.capabilities or components.relations):
        raise store_error("PUBLICATION_NOT_READY", "the generation's model is not complete (not sealed)")
    if components.evidence_coverage and units_without_coverage:
        raise store_error("PUBLICATION_NOT_READY", "source units without evidence coverage")
    if any(channel.required and channel.state != "ready" for channel in manifest.channels):
        raise store_error("PUBLICATION_NOT_READY", "a required channel is not ready")


def check_commit(manifest: PublicationManifest, document_id: DocumentId, *, deleted: bool, paused: bool,
                 approval: ApprovalState | None, active: Generation | None, expected_active: Generation | None) -> bool:
    """Commit rules in order. True when this publication is already the active one (idempotent)."""
    if manifest.document_id != document_id:
        raise store_error("INVALID_REQUEST", "the publication belongs to another document")
    if manifest.status == PublicationStatus.ACTIVE:
        return True
    if deleted:
        raise store_error("DOCUMENT_NOT_FOUND", "document is deleted")
    if manifest.status != PublicationStatus.READY:
        raise store_error("PUBLICATION_NOT_READY", f"the publication is {manifest.status}")
    if paused:
        raise store_error("DOCUMENT_PAUSED", "the document is paused")
    if approval not in PUBLISHABLE:
        raise store_error("SECURITY_APPROVAL_REQUIRED", "the document's approval state does not allow publication")
    if active != expected_active:
        raise store_error("GENERATION_MISMATCH", "the active generation changed")
    return False


def check_abort(manifest: PublicationManifest) -> bool:
    """True when already aborted (idempotent)."""
    if manifest.status == PublicationStatus.ABORTED:
        return True
    if manifest.status not in ABORTABLE:
        raise store_error("INVALID_REQUEST", f"a {manifest.status} publication cannot be aborted")
    return False


class PublicationStore(Protocol):
    def prepare(self, document_id: DocumentId, generation: Generation, components: PublicationComponents,
                fence: JobFence) -> PublicationManifest: ...

    def mark_ready(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest: ...

    def commit(self, document_id: DocumentId, publication_id: PublicationId, expected_active: Generation | None,
               fence: JobFence) -> PublicationManifest: ...

    def abort(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest: ...

    def get(self, publication_id: PublicationId) -> PublicationManifest | None: ...

    def list_for_document(self, document_id: DocumentId) -> list[PublicationManifest]:
        """In generation order."""

    def generation_state(self, document_id: DocumentId) -> DocumentGenerationState | None: ...
