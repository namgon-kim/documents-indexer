"""PostgreSQL PublicationStore (schema `publication`; reads documents, processing, security and model rows).

`commit` locks the document row (`FOR SHARE`), the security state (`FOR SHARE`: assessments and decisions wait),
then the active pointer row (`FOR UPDATE`; for a first publication the pointer insert is the compare-and-set) and
the manifests, then the job row of the fence; the publish worker changes the processing phase in the same
transaction first.
"""
from indexer.contract.common import DocumentId, Generation, PublicationId
from indexer.contract.ingestion import ApprovalState
from indexer.contract.model import ModelVersion
from indexer.contract.publication import (
    DocumentGenerationState,
    PublicationComponents,
    PublicationManifest,
    PublicationStatus,
)
from indexer.store.base import Clock, ensure_not_deleted, new_uuid7, utc_now
from indexer.store.db import Database, jsonb
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence
from indexer.store.jobs.postgres import verify_fence
from indexer.store.publication.interface import (
    check_abort,
    check_commit,
    check_ready,
    new_manifest,
    with_status,
)


class PostgresPublicationStore:
    def __init__(self, db: Database, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def _document(self, conn, document_id: DocumentId) -> dict:
        row = self._db.one(conn, """SELECT d.deleted_at, p.paused FROM {documents}.documents d
            LEFT JOIN {documents}.processing p ON p.document_id = d.document_id
            WHERE d.document_id = %s FOR SHARE OF d""", (document_id,))
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        return row

    def _manifest(self, conn, publication_id: PublicationId, lock: str = "") -> PublicationManifest:
        row = self._db.one(conn, f"SELECT record FROM {{publication}}.manifests WHERE publication_id = %s {lock}",
                           (publication_id,))
        if row is None:
            raise store_error("RESOURCE_NOT_FOUND", "publication does not exist")
        return PublicationManifest.model_validate(row["record"])

    def _save(self, conn, manifest: PublicationManifest) -> PublicationManifest:
        self._db.run(conn, "UPDATE {publication}.manifests SET status = %s, record = %s WHERE publication_id = %s",
                     (manifest.status.value, jsonb(manifest.to_contract()), manifest.publication_id))
        return manifest

    def _active(self, conn, document_id: DocumentId, lock: str = "") -> dict | None:
        return self._db.one(conn, f"""SELECT active_generation, active_publication_id FROM {{publication}}.document_state
            WHERE document_id = %s {lock}""", (document_id,))

    def prepare(self, document_id: DocumentId, generation: Generation, components: PublicationComponents,
                fence: JobFence) -> PublicationManifest:
        with self._db.transaction() as conn:
            ensure_not_deleted(self._document(conn, document_id)["deleted_at"])
            verify_fence(self._db, conn, fence, self._clock())
            existing = self._db.one(conn, """SELECT record FROM {publication}.manifests
                WHERE document_id = %s AND generation = %s""", (document_id, generation))
            if existing is not None:
                return PublicationManifest.model_validate(existing["record"])
            row = self._db.one(conn, """SELECT model_version FROM {model}.generations
                WHERE document_id = %s AND generation = %s""", (document_id, generation))
            if row is None or row["model_version"] is None:
                raise store_error("PUBLICATION_NOT_READY", "the generation has no model version yet")
            active = self._active(conn, document_id)
            manifest = new_manifest(PublicationId(new_uuid7()), document_id, generation,
                                    active["active_generation"] if active else None,
                                    ModelVersion.model_validate(row["model_version"]), components, self._clock())
            inserted = self._db.run(conn, """INSERT INTO {publication}.manifests (publication_id, document_id,
                generation, status, record, created_at) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                                    (manifest.publication_id, document_id, generation, manifest.status.value,
                                     jsonb(manifest.to_contract()), manifest.created_at))
            if not inserted:
                existing = self._db.one(conn, """SELECT record FROM {publication}.manifests
                    WHERE document_id = %s AND generation = %s""", (document_id, generation))
                return PublicationManifest.model_validate(existing["record"])
            return manifest

    def mark_ready(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest:
        with self._db.transaction() as conn:
            manifest = self._manifest(conn, publication_id)
            ensure_not_deleted(self._document(conn, manifest.document_id)["deleted_at"])
            manifest = self._manifest(conn, publication_id, "FOR UPDATE")
            verify_fence(self._db, conn, fence, self._clock())
            key = (manifest.document_id, manifest.generation)
            sealed = self._db.one(conn, """SELECT status = 'sealed' AS sealed FROM {model}.generations
                WHERE document_id = %s AND generation = %s""", key)
            missing = self._db.one(conn, """SELECT count(*) AS n FROM {model}.source_units u
                WHERE u.document_id = %s AND u.generation = %s AND NOT EXISTS (SELECT 1 FROM {model}.coverage c
                  WHERE c.document_id = u.document_id AND c.generation = u.generation
                    AND c.source_unit_id = u.source_unit_id)""", key)
            check_ready(manifest, sealed=bool(sealed and sealed["sealed"]), units_without_coverage=missing["n"])
            if manifest.status == PublicationStatus.READY:
                return manifest
            return self._save(conn, with_status(manifest, PublicationStatus.READY, self._clock()))

    def commit(self, document_id: DocumentId, publication_id: PublicationId, expected_active: Generation | None,
               fence: JobFence) -> PublicationManifest:
        with self._db.transaction() as conn:
            document = self._document(conn, document_id)
            # Shared lock: an assessment or decision (`FOR UPDATE` of the state) waits until this commit ends.
            security = self._db.one(conn, """SELECT approval_state FROM {security}.states WHERE document_id = %s
                FOR SHARE""", (document_id,))
            active = self._active(conn, document_id, "FOR UPDATE")
            manifest = self._manifest(conn, publication_id, "FOR UPDATE")
            verify_fence(self._db, conn, fence, self._clock())
            if check_commit(manifest, document_id, deleted=document["deleted_at"] is not None,
                            paused=bool(document["paused"]),
                            approval=ApprovalState(security["approval_state"]) if security else None,
                            active=active["active_generation"] if active else None, expected_active=expected_active):
                return manifest
            now = self._clock()
            if active is not None:
                previous = self._manifest(conn, active["active_publication_id"], "FOR UPDATE")
                self._save(conn, with_status(previous, PublicationStatus.SUPERSEDED, now))
            if active is None:
                # First publication: no pointer row to lock, so the insert is the compare-and-set. A concurrent
                # first commit waits on the key and then finds the row (`GENERATION_MISMATCH`, rolled back).
                inserted = self._db.run(conn, """INSERT INTO {publication}.document_state (document_id,
                    active_generation, active_publication_id) VALUES (%s, %s, %s) ON CONFLICT (document_id) DO NOTHING""",
                                        (document_id, manifest.generation, publication_id))
                if not inserted:
                    raise store_error("GENERATION_MISMATCH", "the active generation changed")
            else:
                self._db.run(conn, """UPDATE {publication}.document_state SET active_generation = %s,
                    active_publication_id = %s WHERE document_id = %s""",
                             (manifest.generation, publication_id, document_id))
            return self._save(conn, with_status(manifest, PublicationStatus.ACTIVE, now))

    def abort(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest:
        with self._db.transaction() as conn:
            manifest = self._manifest(conn, publication_id, "FOR UPDATE")
            verify_fence(self._db, conn, fence, self._clock())
            if check_abort(manifest):
                return manifest
            return self._save(conn, with_status(manifest, PublicationStatus.ABORTED, self._clock()))

    def get(self, publication_id: PublicationId) -> PublicationManifest | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, "SELECT record FROM {publication}.manifests WHERE publication_id = %s",
                               (publication_id,))
            return PublicationManifest.model_validate(row["record"]) if row else None

    def list_for_document(self, document_id: DocumentId) -> list[PublicationManifest]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {publication}.manifests WHERE document_id = %s
                ORDER BY generation""", (document_id,))
            return [PublicationManifest.model_validate(row["record"]) for row in rows]

    def generation_state(self, document_id: DocumentId) -> DocumentGenerationState | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT d.deleted_at, g.latest_generation, a.active_generation,
                a.active_publication_id FROM {documents}.documents d
                LEFT JOIN {model}.document_generations g ON g.document_id = d.document_id
                LEFT JOIN {publication}.document_state a ON a.document_id = d.document_id
                WHERE d.document_id = %s""", (document_id,))
            if row is None:
                return None
            return DocumentGenerationState(document_id=document_id, active_generation=row["active_generation"],
                                           active_publication_id=row["active_publication_id"],
                                           latest_generation=row["latest_generation"], deleted_at=row["deleted_at"])
