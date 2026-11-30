"""In-memory PublicationStore (reads the document, processing, security and model memory tables)."""
from dataclasses import dataclass

from indexer.contract.common import DocumentId, Generation, PublicationId
from indexer.contract.publication import (
    DocumentGenerationState,
    PublicationComponents,
    PublicationManifest,
    PublicationStatus,
)
from indexer.store.base import Clock, MemoryDatabase, ensure_not_deleted, new_uuid7, utc_now
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence
from indexer.store.jobs.memory import document_paused, verify_fence
from indexer.store.publication.interface import (
    check_abort,
    check_commit,
    check_ready,
    new_manifest,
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

    def mark_ready(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest:
        with self._db.transaction():
            manifest = self._manifest(publication_id)
            ensure_not_deleted(self._document(manifest.document_id).deleted_at)
            verify_fence(self._db, fence, self._clock())
            key = (manifest.document_id, manifest.generation)
            row = self._db.table(GENERATIONS).get(key)
            units = [unit_key[2] for unit_key in self._db.table(SOURCE_UNITS) if unit_key[:2] == key]
            covered = {coverage_key[2] for coverage_key in self._db.table(COVERAGE) if coverage_key[:2] == key}
            check_ready(manifest, sealed=row is not None and row.status == "sealed",
                        units_without_coverage=len(set(units) - covered))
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
