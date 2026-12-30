"""In-memory PublicationStore (reads the document, processing, security and model memory tables)."""
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from indexer.contract.common import (
    DocumentId,
    Generation,
    PublicationId,
    RepresentationId,
    RequestContext,
    SnapshotId,
)
from indexer.contract.publication import (
    ChannelPublication,
    DocumentGenerationState,
    EmbeddingSpace,
    PublicationComponents,
    PublicationEmbeddingSpace,
    PublicationManifest,
    PublicationStatus,
    ReadSnapshot,
)
from indexer.contract.search import EmbeddingRecord, Representation, RepresentationMembership
from indexer.store.base import Clock, MemoryDatabase, ensure_not_deleted, new_uuid7, same_or_conflict, utc_now
from indexer.store.datasets.memory import DATASETS as DATASET_ROWS
from indexer.store.datasets.memory import GENERATIONS as DATASET_GENERATIONS
from indexer.store.errors import StoreError, store_error
from indexer.store.jobs.interface import JobFence
from indexer.store.jobs.memory import document_paused, verify_fence
from indexer.store.publication.interface import (
    ComponentCheck,
    SnapshotDocument,
    check_abort,
    check_commit,
    check_members,
    check_preparing,
    check_ready,
    check_snapshot,
    new_manifest,
    snapshot_visibility,
    unready_channels,
    with_channel,
    with_space,
    with_status,
)

MANIFESTS = "publication.manifests"
ACTIVE = "publication.document_state"
DOCUMENTS = "documents.documents"
SECURITY_STATES = "security.states"
COUNTERS = "model.document_generations"
GENERATIONS = "model.generations"
SOURCE_UNITS = "model.source_units"
COVERAGE = "model.coverage"
REPRESENTATIONS = "model.representations"
EMBEDDINGS = "model.embedding_records"
SPACE_LIMITS = "model.space_input_limits"
SNAPSHOT_LIMITS = "model.snapshot_input_limits"
EMBEDDING_SPLITS = "model.embedding_splits"
RELEASED = frozenset({PublicationStatus.ABORTED, PublicationStatus.RETIRED})
MEMBERSHIPS = "publication.memberships"
SNAPSHOTS = "publication.snapshots"
SNAPSHOT_DOCUMENTS = "publication.snapshot_documents"


@dataclass(frozen=True)
class _Active:
    generation: Generation
    publication_id: PublicationId


def active_pointer(db: MemoryDatabase, document_id: DocumentId) -> tuple[Generation | None, PublicationId | None]:
    row = db.table(ACTIVE).get(document_id)
    return (row.generation, row.publication_id) if row else (None, None)


class MemoryPublicationStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def _document(self, document_id: DocumentId):
        row = self._db.table(DOCUMENTS).get(document_id)
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        return row

    def _manifest(self, publication_id: PublicationId) -> PublicationManifest:
        manifest = self._db.table(MANIFESTS).get(publication_id)
        if manifest is None:
            raise store_error("RESOURCE_NOT_FOUND", "publication does not exist")
        return manifest

    def _save(self, manifest: PublicationManifest) -> PublicationManifest:
        self._db.table(MANIFESTS)[manifest.publication_id] = manifest
        return manifest

    def prepare(self, document_id: DocumentId, generation: Generation, components: PublicationComponents,
                fence: JobFence) -> PublicationManifest:
        with self._db.transaction():
            ensure_not_deleted(self._document(document_id).deleted_at)
            verify_fence(self._db, fence, self._clock())
            for manifest in self._db.table(MANIFESTS).values():
                if manifest.document_id == document_id and manifest.generation == generation:
                    return manifest
            row = self._db.table(GENERATIONS).get((document_id, generation))
            if row is None or row.model_version is None:
                raise store_error("PUBLICATION_NOT_READY", "the generation has no model version yet")
            return self._save(new_manifest(PublicationId(new_uuid7()), document_id, generation,
                                           active_pointer(self._db, document_id)[0], row.model_version, components,
                                           self._clock()))

    def _writable(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest:
        manifest = self._manifest(publication_id)
        ensure_not_deleted(self._document(manifest.document_id).deleted_at)
        verify_fence(self._db, fence, self._clock())
        check_preparing(manifest)
        return manifest

    def record_representations(self, publication_id: PublicationId, representations: Sequence[Representation],
                               memberships: Sequence[RepresentationMembership], fence: JobFence
                               ) -> PublicationManifest:
        with self._db.transaction():
            manifest = self._writable(publication_id, fence)
            check_members(manifest, representations, memberships)
            stored = self._db.table(REPRESENTATIONS)
            for item in representations:
                if not same_or_conflict(stored.get(item.representation_id), item, "representation"):
                    stored[item.representation_id] = item
            members = self._db.table(MEMBERSHIPS)
            for member in memberships:
                key = (publication_id, member.representation_id)
                if not same_or_conflict(members.get(key), member, "membership"):
                    members[key] = member
            count = sum(1 for key in members if key[0] == publication_id)
            return self._save(manifest.model_copy(update={"representation_count": count}))

    def record_embedding_space(self, publication_id: PublicationId, space: PublicationEmbeddingSpace,
                               fence: JobFence) -> PublicationManifest:
        with self._db.transaction():
            return self._save(with_space(self._writable(publication_id, fence), space))

    def record_channel(self, publication_id: PublicationId, channel: ChannelPublication, fence: JobFence
                       ) -> PublicationManifest:
        with self._db.transaction():
            return self._save(with_channel(self._writable(publication_id, fence), channel))

    def record_embeddings(self, records: Sequence[EmbeddingRecord], fence: JobFence,
                          split_bytes: Mapping[RepresentationId, int | None] | None = None) -> None:
        with self._db.transaction():
            verify_fence(self._db, fence, self._clock())
            table, splits = self._db.table(EMBEDDINGS), self._db.table(EMBEDDING_SPLITS)
            for record in records:
                if record.representation_id not in self._db.table(REPRESENTATIONS):
                    raise store_error("INVALID_REQUEST", "embedding record of an unknown representation")
                key = (record.representation_id, record.embedding_contract)
                if key not in table:
                    splits[key] = (split_bytes or {}).get(record.representation_id)
                if not same_or_conflict(table.get(key), record, "embedding record"):
                    table[key] = record

    def embedding_records(self, embedding_contract: str, representation_ids: Collection[RepresentationId]
                          ) -> dict[RepresentationId, EmbeddingRecord]:
        with self._db.transaction():
            table = self._db.table(EMBEDDINGS)
            return {rep_id: table[(rep_id, embedding_contract)] for rep_id in representation_ids
                    if (rep_id, embedding_contract) in table}

    def embedding_splits(self, embedding_contract: str, representation_ids: Collection[RepresentationId]
                         ) -> dict[RepresentationId, int | None]:
        with self._db.transaction():
            splits = self._db.table(EMBEDDING_SPLITS)
            return {rep_id: splits[(rep_id, embedding_contract)] for rep_id in representation_ids
                    if (rep_id, embedding_contract) in splits}

    def space_input_limit(self, embedding_contract: str, learned_by: datetime | None = None) -> int | None:
        with self._db.transaction():
            learned = [limit for limit, at in self._db.table(SPACE_LIMITS).get(embedding_contract, ())
                       if learned_by is None or at <= learned_by]
            return min(learned) if learned else None

    def lower_space_input_limit(self, embedding_contract: str, max_input_bytes: int) -> int:
        with self._db.transaction():
            table = self._db.table(SPACE_LIMITS)
            learned = table.get(embedding_contract, ())
            if not learned or max_input_bytes < min(limit for limit, _ in learned):
                table[embedding_contract] = (*learned, (max_input_bytes, self._clock()))
            return min(limit for limit, _ in table[embedding_contract])

    def snapshot_input_limit(self, snapshot_id: str, embedding_contract: str) -> int | None:
        with self._db.transaction():
            return self._db.table(SNAPSHOT_LIMITS).get((snapshot_id, embedding_contract))

    def lower_snapshot_input_limit(self, snapshot_id: str, embedding_contract: str, max_input_bytes: int) -> int:
        with self._db.transaction():
            table, key = self._db.table(SNAPSHOT_LIMITS), (snapshot_id, embedding_contract)
            table[key] = min(table.get(key, max_input_bytes), max_input_bytes)
            return table[key]

    def member_publications(self, representation_ids: Collection[RepresentationId]
                            ) -> dict[RepresentationId, set[PublicationId]]:
        with self._db.transaction():
            wanted, manifests = set(representation_ids), self._db.table(MANIFESTS)
            found: dict[RepresentationId, set[PublicationId]] = {}
            for publication_id, representation_id in self._db.table(MEMBERSHIPS):
                manifest = manifests.get(publication_id)
                if representation_id in wanted and manifest is not None and manifest.status not in RELEASED:
                    found.setdefault(representation_id, set()).add(publication_id)
            return found

    def unused_representations(self, representation_ids: Collection[RepresentationId]) -> set[RepresentationId]:
        return set(representation_ids) - set(self.member_publications(representation_ids))

    @contextmanager
    def write_guard(self, publication_id: PublicationId, fence: JobFence) -> Iterator[None]:
        with self._db.transaction():  # memory transactions run one at a time
            self._writable(publication_id, fence)
            yield

    def writable(self, publication_id: PublicationId, fence: JobFence | None = None) -> bool:
        with self._db.transaction():
            manifest = self._db.table(MANIFESTS).get(publication_id)
            if manifest is None or manifest.status in RELEASED:
                return False
            document = self._db.table(DOCUMENTS).get(manifest.document_id)
            if document is None or document.deleted_at is not None:
                return False
            if fence is not None:
                try:
                    verify_fence(self._db, fence, self._clock())
                except StoreError:
                    return False
            return True

    def list_memberships(self, publication_id: PublicationId) -> list[RepresentationMembership]:
        with self._db.transaction():
            return [member for key, member in sorted(self._db.table(MEMBERSHIPS).items()) if key[0] == publication_id]

    def memberships_of(self, pairs: Collection[tuple[PublicationId, RepresentationId]]
                       ) -> dict[tuple[PublicationId, RepresentationId], RepresentationMembership]:
        with self._db.transaction():
            table = self._db.table(MEMBERSHIPS)
            return {pair: table[pair] for pair in pairs if pair in table}

    def representations_of_kinds(self, publication_id: PublicationId, kinds: Collection[str]
                                 ) -> list[Representation]:
        wanted = {str(kind) for kind in kinds}
        with self._db.transaction():
            table = self._db.table(REPRESENTATIONS)
            found = [table[rep_id] for pub_id, rep_id in sorted(self._db.table(MEMBERSHIPS))
                     if pub_id == publication_id and rep_id in table]
        return [item for item in found if item.kind.value in wanted]

    def get_representations(self, representation_ids: Collection[RepresentationId]
                            ) -> dict[RepresentationId, Representation]:
        with self._db.transaction():
            table = self._db.table(REPRESENTATIONS)
            return {rep_id: table[rep_id] for rep_id in representation_ids if rep_id in table}

    def _check(self, manifest: PublicationManifest) -> ComponentCheck:
        key = (manifest.document_id, manifest.generation)
        row = self._db.table(GENERATIONS).get(key)
        units = [unit_key[2] for unit_key in self._db.table(SOURCE_UNITS) if unit_key[:2] == key]
        covered = {coverage_key[2] for coverage_key in self._db.table(COVERAGE) if coverage_key[:2] == key}
        members = [rep_id for pub_id, rep_id in self._db.table(MEMBERSHIPS) if pub_id == manifest.publication_id]
        stored = sum(1 for rep_id in members if rep_id in self._db.table(REPRESENTATIONS))
        datasets = self._db.table(DATASET_GENERATIONS).get(key)
        return ComponentCheck(row is not None and row.status == "sealed", len(set(units) - covered), stored,
                              manifest.representation_count, unready_channels(manifest),
                              datasets_complete=datasets is not None and datasets.table_count == sum(
                                  1 for item in self._db.table(DATASET_ROWS).values()
                                  if (item.document_id, item.generation) == key and item.status in ("ready", "failed")))

    def mark_ready(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest:
        with self._db.transaction():
            manifest = self._manifest(publication_id)
            ensure_not_deleted(self._document(manifest.document_id).deleted_at)
            verify_fence(self._db, fence, self._clock())
            check_ready(manifest, self._check(manifest))
            if manifest.status == PublicationStatus.READY:
                return manifest
            return self._save(with_status(manifest, PublicationStatus.READY, self._clock()))

    def commit(self, document_id: DocumentId, publication_id: PublicationId, expected_active: Generation | None,
               fence: JobFence) -> PublicationManifest:
        with self._db.transaction():
            manifest = self._manifest(publication_id)
            document = self._document(document_id)
            verify_fence(self._db, fence, self._clock())
            security = self._db.table(SECURITY_STATES).get(document_id)
            active, active_id = active_pointer(self._db, document_id)
            if check_commit(manifest, document_id, deleted=document.deleted_at is not None,
                            paused=document_paused(self._db, document_id),
                            approval=security.approval_state if security else None, active=active,
                            expected_active=expected_active):
                return manifest
            now = self._clock()
            if active_id is not None:
                self._save(with_status(self._manifest(active_id), PublicationStatus.SUPERSEDED, now))
            self._db.table(ACTIVE)[document_id] = _Active(manifest.generation, publication_id)
            return self._save(with_status(manifest, PublicationStatus.ACTIVE, now))

    def abort(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest:
        with self._db.transaction():
            manifest = self._manifest(publication_id)
            verify_fence(self._db, fence, self._clock())
            if check_abort(manifest):
                return manifest
            return self._save(with_status(manifest, PublicationStatus.ABORTED, self._clock()))

    def discard(self, publication_id: PublicationId) -> PublicationManifest:
        with self._db.transaction():
            manifest = self._manifest(publication_id)
            if check_abort(manifest):
                return manifest
            return self._save(with_status(manifest, PublicationStatus.ABORTED, self._clock()))

    def get(self, publication_id: PublicationId) -> PublicationManifest | None:
        with self._db.transaction():
            return self._db.table(MANIFESTS).get(publication_id)

    def list_for_document(self, document_id: DocumentId) -> list[PublicationManifest]:
        with self._db.transaction():
            return sorted((manifest for manifest in self._db.table(MANIFESTS).values()
                           if manifest.document_id == document_id), key=lambda manifest: manifest.generation)

    def generation_state(self, document_id: DocumentId) -> DocumentGenerationState | None:
        with self._db.transaction():
            document = self._db.table(DOCUMENTS).get(document_id)
            if document is None:
                return None
            active, active_id = active_pointer(self._db, document_id)
            return DocumentGenerationState(document_id=document_id, active_generation=active,
                                           active_publication_id=active_id,
                                           latest_generation=self._db.table(COUNTERS).get(document_id),
                                           deleted_at=document.deleted_at)

    # --- read snapshots (4.4) ------------------------------------------------------------------------------

    def capture_snapshot(self, request_context: RequestContext, embedding_spaces: Sequence[EmbeddingSpace],
                         document_ids: Collection[DocumentId], expires_at: datetime | None,
                         accessible: Callable[[DocumentId], bool] | None = None) -> ReadSnapshot:
        from indexer.store.documents.memory import MemoryDocumentStore

        documents = MemoryDocumentStore(self._db, clock=self._clock)
        with self._db.transaction():
            snapshot = ReadSnapshot(snapshot_id=SnapshotId(new_uuid7()), captured_at=self._clock(),
                                    request_context=request_context, embedding_spaces=list(embedding_spaces),
                                    expires_at=expires_at)
            self._db.table(SNAPSHOTS)[snapshot.snapshot_id] = snapshot
            for document_id in sorted(set(document_ids)):
                record = documents.get_document(document_id)
                processing = documents.get_processing_state(document_id)
                if record is None or record.deleted_at is not None or processing is None:
                    continue
                if accessible is not None and not accessible(document_id):
                    continue  # judged again at the capture: the upper bound is this point's
                generation, publication_id = active_pointer(self._db, document_id)
                self._db.table(SNAPSHOT_DOCUMENTS)[(snapshot.snapshot_id, document_id)] = SnapshotDocument(
                    snapshot_visibility(record.document, generation, processing.phase), publication_id)
            return snapshot

    def get_snapshot(self, snapshot_id: SnapshotId) -> ReadSnapshot | None:
        with self._db.transaction():
            return check_snapshot(self._db.table(SNAPSHOTS).get(snapshot_id), self._clock())

    def snapshot_documents(self, snapshot_id: SnapshotId) -> list[SnapshotDocument]:
        with self._db.transaction():
            return [row for key, row in sorted(self._db.table(SNAPSHOT_DOCUMENTS).items(), key=lambda item: item[0])
                    if key[0] == snapshot_id]

    def visible_generation(self, snapshot_id: SnapshotId, document_id: DocumentId) -> Generation | None:
        with self._db.transaction():
            row = self._db.table(SNAPSHOT_DOCUMENTS).get((snapshot_id, document_id))
            return row.visibility.visible_generation if row else None

    # --- retention (4.6) -------------------------------------------------------------------------------------

    def retire_unreferenced(self, now: datetime) -> list[PublicationId]:
        with self._db.transaction():
            live = {snapshot_id for snapshot_id, snapshot in self._db.table(SNAPSHOTS).items()
                    if snapshot.expires_at is None or snapshot.expires_at > now}
            referenced = {row.publication_id for key, row in self._db.table(SNAPSHOT_DOCUMENTS).items()
                          if key[0] in live}
            retired = []
            for manifest in list(self._db.table(MANIFESTS).values()):
                if manifest.status == PublicationStatus.SUPERSEDED and manifest.publication_id not in referenced:
                    self._save(with_status(manifest, PublicationStatus.RETIRED, now))
                    retired.append(manifest.publication_id)
            return sorted(retired)

    def _drop_orphans(self, document_id: DocumentId) -> list[RepresentationId]:
        used = {rep_id for _, rep_id in self._db.table(MEMBERSHIPS)}
        orphans = sorted(rep_id for rep_id, item in self._db.table(REPRESENTATIONS).items()
                         if item.document_id == document_id and rep_id not in used)
        for rep_id in orphans:
            del self._db.table(REPRESENTATIONS)[rep_id]
        for key in [key for key in self._db.table(EMBEDDINGS) if key[0] in set(orphans)]:
            del self._db.table(EMBEDDINGS)[key]
        return orphans

    def release_publication(self, publication_id: PublicationId) -> list[RepresentationId]:
        with self._db.transaction():
            manifest = self._manifest(publication_id)
            if manifest.status not in (PublicationStatus.RETIRED, PublicationStatus.ABORTED):
                raise store_error("INVALID_REQUEST", "only retired or aborted publications are released")
            for key in [key for key in self._db.table(MEMBERSHIPS) if key[0] == publication_id]:
                del self._db.table(MEMBERSHIPS)[key]
            return self._drop_orphans(manifest.document_id)

    def remove_document(self, document_id: DocumentId) -> list[RepresentationId]:
        with self._db.transaction():
            if self._document(document_id).deleted_at is None:
                raise store_error("INVALID_REQUEST", "only a deleted document's representations are removed")
            for key in [key for key, member in self._db.table(MEMBERSHIPS).items()
                        if member.element_refs[0].document_id == document_id]:
                del self._db.table(MEMBERSHIPS)[key]
            return self._drop_orphans(document_id)

