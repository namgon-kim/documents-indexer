"""PublicationStore (contract 4.1, 4.2, 4.4, 4.5, 5.1; plans P-06, P-07, P-09, P-13 storage side).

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

Representations and channels (5.1, 4.2; plan P-06, P-07)
- `record_representations` stores immutable representations (same id, same content: no-op; other content is
  rejected) and the publication's memberships (element refs, quality, validity of this generation), only while
  the publication is `preparing` (`PUBLICATION_NOT_PREPARING`). `representation_count` follows the memberships.
- `record_embedding_space`, `record_channel` add or replace an embedding space / a channel entry of a preparing
  manifest; `record_embeddings` stores `EmbeddingRecord`s (one per representation and space, idempotent).
- `mark_ready` reads the stored results behind the declared components (sealed model, coverage of every source
  unit, memberships against `representation_count`, required channels) and requires all.

Read snapshots (4.4; plan P-08 candidate A, P-09)
- `capture_snapshot` fixes, in one transaction, the documents the caller (`access`) found accessible: their
  active publication at that moment (the internal filter value: the visible publication id per document) and
  the snapshot-time scope values (`DocumentVisibility`). Publications activated later are not visible; documents
  allowed later are not added. Deletion, security state and current access are judged on every read by the
  caller from current values (4.4 우선 규칙).
- A snapshot past `expires_at` is `SNAPSHOT_EXPIRED`.

Retention (4.6; plan P-13)
- `retire_unreferenced` moves `superseded` publications that no unexpired snapshot shows to `retired`;
  `release_publication` removes the memberships of a retired or aborted publication and the representations no
  membership uses any more (their ids are returned so the search indexes drop them); `remove_document` removes
  the memberships and representations of a deleted document.
"""
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from indexer.contract.common import (
    DocumentId,
    Generation,
    PublicationId,
    RepresentationId,
    RequestContext,
    SnapshotId,
)
from indexer.contract.ingestion import ApprovalState
from indexer.contract.model import ModelVersion
from indexer.contract.publication import (
    ChannelPublication,
    DocumentGenerationState,
    DocumentVisibility,
    EmbeddingSpace,
    PublicationComponents,
    PublicationEmbeddingSpace,
    PublicationManifest,
    PublicationStatus,
    ReadSnapshot,
)
from indexer.contract.search import EmbeddingRecord, Representation, RepresentationMembership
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


@dataclass(frozen=True)
class ComponentCheck:
    """What the stored results show for the declared components (4.2, 4.5), checked by `mark_ready`."""
    sealed: bool
    units_without_coverage: int
    membership_count: int
    representation_count: int
    unready_required_channels: tuple[str, ...]
    datasets_complete: bool = True  # every table element has a ready or failed dataset (design table-datasets §10.2)

    def problems(self, components: PublicationComponents) -> list[str]:
        found = []
        if not self.sealed and (components.elements or components.capabilities or components.relations):
            found.append("the generation's model is not complete (not sealed)")
        if components.evidence_coverage and self.units_without_coverage:
            found.append("source units without evidence coverage")
        if self.membership_count != self.representation_count:
            found.append("the stored memberships do not match representation_count")
        if self.unready_required_channels:
            found.append("a required channel is not ready")
        if components.datasets and not self.datasets_complete:
            found.append("the generation's table datasets are not complete")
        return found


def channel_key(channel: ChannelPublication) -> tuple[str, str]:
    return channel.channel.value, channel.embedding_contract or ""


def unready_channels(manifest: PublicationManifest) -> tuple[str, ...]:
    return tuple(":".join(channel_key(channel)) for channel in manifest.channels
                 if channel.required and channel.state != "ready")


def check_ready(manifest: PublicationManifest, check: ComponentCheck) -> None:
    """4.2 준비 완료 조건 over the stored results."""
    if manifest.status == PublicationStatus.READY:
        return
    if manifest.status != PublicationStatus.PREPARING:
        raise store_error("PUBLICATION_NOT_READY", f"the publication is {manifest.status}")
    problems = check.problems(manifest.components)
    if problems:
        raise store_error("PUBLICATION_NOT_READY", problems[0])


def check_preparing(manifest: PublicationManifest) -> None:
    if manifest.status != PublicationStatus.PREPARING:
        raise store_error("PUBLICATION_NOT_PREPARING", f"the publication is {manifest.status}")


def check_members(manifest: PublicationManifest, representations: Sequence[Representation],
                  memberships: Sequence[RepresentationMembership]) -> None:
    ids = {item.representation_id for item in representations}
    for item in representations:
        if item.document_id != manifest.document_id:
            raise store_error("INVALID_REQUEST", "a representation belongs to another document")
    for member in memberships:
        if member.publication_id != manifest.publication_id or member.representation_id not in ids:
            raise store_error("INVALID_REQUEST", "a membership must name this publication and a given representation")
        if any(ref.document_id != manifest.document_id or ref.generation != manifest.generation
               for ref in member.element_refs):
            raise store_error("INVALID_REQUEST", "membership element refs must be of the publication's generation")


def with_channel(manifest: PublicationManifest, channel: ChannelPublication) -> PublicationManifest:
    channels = [item for item in manifest.channels if channel_key(item) != channel_key(channel)] + [channel]
    channels.sort(key=channel_key)
    return manifest.model_copy(update={"channels": channels})


def with_space(manifest: PublicationManifest, space: PublicationEmbeddingSpace) -> PublicationManifest:
    spaces = [item for item in manifest.embedding_spaces if item.embedding_contract != space.embedding_contract]
    return manifest.model_copy(update={"embedding_spaces": [*spaces, space]})


def check_snapshot(snapshot: ReadSnapshot | None, now: datetime) -> ReadSnapshot | None:
    if snapshot is not None and snapshot.expires_at is not None and snapshot.expires_at <= now:
        raise store_error("SNAPSHOT_EXPIRED", "the snapshot's retention has ended")
    return snapshot


def snapshot_visibility(document, generation: Generation | None, phase) -> DocumentVisibility:
    return DocumentVisibility(document_id=document.document_id, visible_generation=generation, phase=phase,
                              **({"parent_document_id": document.parent.document_id} if document.parent else {}),
                              collection_id=document.collection_id, tags=list(document.tags),
                              validity=document.validity, effective_date=document.effective_date)


@dataclass(frozen=True)
class SnapshotDocument:
    """One document of a snapshot: its `DocumentVisibility` and the visible publication (internal value)."""
    visibility: DocumentVisibility
    publication_id: PublicationId | None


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

    def record_representations(self, publication_id: PublicationId, representations: Sequence[Representation],
                               memberships: Sequence[RepresentationMembership], fence: JobFence
                               ) -> PublicationManifest: ...

    def record_embedding_space(self, publication_id: PublicationId, space: PublicationEmbeddingSpace,
                               fence: JobFence) -> PublicationManifest: ...

    def record_channel(self, publication_id: PublicationId, channel: ChannelPublication, fence: JobFence
                       ) -> PublicationManifest: ...

    def record_embeddings(self, records: Sequence[EmbeddingRecord], fence: JobFence,
                          split_bytes: Mapping[RepresentationId, int | None] | None = None) -> None:
        """Record each representation's embedding in a space once, with its split plan (`split_bytes`: the input
        limit its parts were made with, None = whole). The plan is fixed with the record: later indexing and
        retries split the representation the same way."""

    def embedding_splits(self, embedding_contract: str, representation_ids: Collection[RepresentationId]
                         ) -> dict[RepresentationId, int | None]:
        """The recorded split plans (`split_bytes`) of the representations that have a record in the space."""

    def embedding_records(self, embedding_contract: str, representation_ids: Collection[RepresentationId]
                          ) -> dict[RepresentationId, EmbeddingRecord]: ...

    def space_input_limit(self, embedding_contract: str, learned_by: datetime | None = None) -> int | None:
        """The lowest input limit learned for the space from its provider's length errors (`learned_by`: only
        those learned at or before that time — a snapshot's capture). None: none learned."""

    def lower_space_input_limit(self, embedding_contract: str, max_input_bytes: int) -> int:
        """Record a learned limit (now); a lower one already learned stays. Returns the lowest."""

    def snapshot_input_limit(self, snapshot_id: str, embedding_contract: str) -> int | None:
        """The limit one run lowered for its own queries (None: none)."""

    def lower_snapshot_input_limit(self, snapshot_id: str, embedding_contract: str, max_input_bytes: int) -> int: ...

    def member_publications(self, representation_ids: Collection[RepresentationId]
                            ) -> dict[RepresentationId, set[PublicationId]]:
        """The publications each representation is a member of, released ones (`aborted`, `retired`) excluded:
        the authoritative membership an index entry is rebuilt from."""

    def unused_representations(self, representation_ids: Collection[RepresentationId]) -> set[RepresentationId]:
        """Those of the representations no unreleased publication uses now (checked at the index cleanup
        boundary: a representation a newer publication brought back is not removed)."""

    def write_guard(self, publication_id: PublicationId, fence: JobFence) -> AbstractContextManager:
        """A transaction in which index entries of the publication are written: it checks first, with the rows
        locked until it ends, that the document is not deleted, the publication is still `preparing` and the job
        holds its lease (`DOCUMENT_NOT_FOUND`, `STALE_WORKER`, `INVALID_REQUEST`). Stores using the same database
        join it, so a deletion waits for the write or the write sees the deletion."""

    def writable(self, publication_id: PublicationId, fence: JobFence | None = None) -> bool:
        """Whether index entries may still be written for the publication: its document is not deleted, it is
        not released (`aborted`, `retired`) and, with `fence`, the writing job still holds its lease."""

    def list_memberships(self, publication_id: PublicationId) -> list[RepresentationMembership]: ...

    def memberships_of(self, pairs: Collection[tuple[PublicationId, RepresentationId]]
                       ) -> dict[tuple[PublicationId, RepresentationId], RepresentationMembership]: ...

    def representations_of_kinds(self, publication_id: PublicationId, kinds: Collection[str]
                                 ) -> list[Representation]:
        """The publication's representations of the given kinds, by id (the generated summaries: few among
        many, read without loading every membership)."""

    def get_representations(self, representation_ids: Collection[RepresentationId]
                            ) -> dict[RepresentationId, Representation]: ...

    def mark_ready(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest: ...

    def commit(self, document_id: DocumentId, publication_id: PublicationId, expected_active: Generation | None,
               fence: JobFence) -> PublicationManifest: ...

    def abort(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest: ...

    def discard(self, publication_id: PublicationId) -> PublicationManifest:
        """Abort a `preparing` or `ready` publication whose `publish` job a new request discarded (3.16): no worker
        holds it, so there is no fence. Committing or later cannot be discarded."""

    def get(self, publication_id: PublicationId) -> PublicationManifest | None: ...

    def list_for_document(self, document_id: DocumentId) -> list[PublicationManifest]:
        """In generation order."""

    def generation_state(self, document_id: DocumentId) -> DocumentGenerationState | None: ...

    def capture_snapshot(self, request_context: RequestContext, embedding_spaces: Sequence[EmbeddingSpace],
                         document_ids: Collection[DocumentId], expires_at: datetime | None,
                         accessible: Callable[[DocumentId], bool] | None = None) -> ReadSnapshot:
        """`accessible` judges each document again inside the capture transaction, with its document and security
        rows locked until it ends: the upper bound is fixed at one consistent point (4.4)."""

    def get_snapshot(self, snapshot_id: SnapshotId) -> ReadSnapshot | None:
        """`SNAPSHOT_EXPIRED` past `expires_at`."""

    def snapshot_documents(self, snapshot_id: SnapshotId) -> list[SnapshotDocument]:
        """In `document_id` order."""

    def visible_generation(self, snapshot_id: SnapshotId, document_id: DocumentId) -> Generation | None: ...

    def retire_unreferenced(self, now: datetime) -> list[PublicationId]: ...

    def release_publication(self, publication_id: PublicationId) -> list[RepresentationId]: ...

    def remove_document(self, document_id: DocumentId) -> list[RepresentationId]: ...
