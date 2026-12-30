"""PostgreSQL PublicationStore (schema `publication`, representations and embedding records in `model`; reads
documents, processing, security and model rows).

`commit` locks the document row (`FOR SHARE`), the security state (`FOR SHARE`: assessments and decisions wait),
then the active pointer row (`FOR UPDATE`; for a first publication the pointer insert is the compare-and-set) and
the manifests, then the job row of the fence; the publish worker runs it in the transaction that ends its job,
which has the document, processing and security rows locked already (`JobContext.ending`).
"""
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime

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
from indexer.store.base import Clock, ensure_not_deleted, new_uuid7, same_or_conflict, utc_now
from indexer.store.db import Database, jsonb
from indexer.store.errors import StoreError, store_error
from indexer.store.jobs.interface import JobFence
from indexer.store.jobs.postgres import verify_fence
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

    def _writable(self, conn, publication_id: PublicationId, fence: JobFence) -> PublicationManifest:
        manifest = self._manifest(conn, publication_id)
        ensure_not_deleted(self._document(conn, manifest.document_id)["deleted_at"])
        manifest = self._manifest(conn, publication_id, "FOR UPDATE")
        verify_fence(self._db, conn, fence, self._clock())
        check_preparing(manifest)
        return manifest

    def record_representations(self, publication_id: PublicationId, representations: Sequence[Representation],
                               memberships: Sequence[RepresentationMembership], fence: JobFence
                               ) -> PublicationManifest:
        with self._db.transaction() as conn:
            manifest = self._writable(conn, publication_id, fence)
            check_members(manifest, representations, memberships)
            for item in representations:
                inserted = self._db.run(conn, """INSERT INTO {model}.representations (representation_id, document_id,
                    kind, element_type, page_numbers, excluded_from_fact_search, record)
                    VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                                        (item.representation_id, item.document_id, item.kind.value,
                                         str(item.element_type), item.page_numbers, item.excluded_from_fact_search,
                                         jsonb(item.to_contract())))
                if not inserted:
                    stored = self._db.one(conn, """SELECT record FROM {model}.representations
                        WHERE representation_id = %s""", (item.representation_id,))
                    same_or_conflict(Representation.model_validate(stored["record"]), item, "representation")
            for member in memberships:
                inserted = self._db.run(conn, """INSERT INTO {publication}.memberships (publication_id,
                    representation_id, document_id, quality_status, validity, record)
                    VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                                        (publication_id, member.representation_id, manifest.document_id,
                                         member.quality_status.value, member.validity.value,
                                         jsonb(member.to_contract())))
                if not inserted:
                    stored = self._db.one(conn, """SELECT record FROM {publication}.memberships
                        WHERE publication_id = %s AND representation_id = %s""",
                                          (publication_id, member.representation_id))
                    same_or_conflict(RepresentationMembership.model_validate(stored["record"]), member, "membership")
            count = self._db.one(conn, "SELECT count(*) AS n FROM {publication}.memberships WHERE publication_id = %s",
                                 (publication_id,))["n"]
            return self._save(conn, manifest.model_copy(update={"representation_count": count}))

    def record_embedding_space(self, publication_id: PublicationId, space: PublicationEmbeddingSpace,
                               fence: JobFence) -> PublicationManifest:
        with self._db.transaction() as conn:
            return self._save(conn, with_space(self._writable(conn, publication_id, fence), space))

    def record_channel(self, publication_id: PublicationId, channel: ChannelPublication, fence: JobFence
                       ) -> PublicationManifest:
        with self._db.transaction() as conn:
            return self._save(conn, with_channel(self._writable(conn, publication_id, fence), channel))

    def record_embeddings(self, records: Sequence[EmbeddingRecord], fence: JobFence,
                          split_bytes: Mapping[RepresentationId, int | None] | None = None) -> None:
        with self._db.transaction() as conn:
            verify_fence(self._db, conn, fence, self._clock())
            for record in records:
                inserted = self._db.run(conn, """INSERT INTO {model}.embedding_records (representation_id,
                    embedding_contract, embedding_input_hash, split_bytes, record) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING""", (record.representation_id, record.embedding_contract,
                                                record.embedding_input_hash,
                                                (split_bytes or {}).get(record.representation_id),
                                                jsonb(record.to_contract())))
                if not inserted:
                    stored = self._db.one(conn, """SELECT record FROM {model}.embedding_records
                        WHERE representation_id = %s AND embedding_contract = %s""",
                                          (record.representation_id, record.embedding_contract))
                    same_or_conflict(EmbeddingRecord.model_validate(stored["record"]), record, "embedding record")

    def space_input_limit(self, embedding_contract: str, learned_by: datetime | None = None) -> int | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT min(max_input_bytes) AS limit FROM {model}.space_input_limits
                WHERE embedding_contract = %s AND (%s::timestamptz IS NULL OR learned_at <= %s)""",
                               (embedding_contract, learned_by, learned_by))
            return row["limit"]

    def lower_space_input_limit(self, embedding_contract: str, max_input_bytes: int) -> int:
        with self._db.transaction() as conn:
            self._db.run(conn, """INSERT INTO {model}.space_input_limits (embedding_contract, max_input_bytes,
                learned_at) SELECT %s, %s, %s WHERE NOT EXISTS (SELECT 1 FROM {model}.space_input_limits
                WHERE embedding_contract = %s AND max_input_bytes <= %s) ON CONFLICT DO NOTHING""",
                         (embedding_contract, max_input_bytes, self._clock(), embedding_contract, max_input_bytes))
            return self.space_input_limit(embedding_contract)

    def snapshot_input_limit(self, snapshot_id: str, embedding_contract: str) -> int | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT max_input_bytes FROM {model}.snapshot_input_limits
                WHERE snapshot_id = %s AND embedding_contract = %s""", (snapshot_id, embedding_contract))
            return row["max_input_bytes"] if row else None

    def lower_snapshot_input_limit(self, snapshot_id: str, embedding_contract: str, max_input_bytes: int) -> int:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """INSERT INTO {model}.snapshot_input_limits (snapshot_id, embedding_contract,
                max_input_bytes) VALUES (%s, %s, %s) ON CONFLICT (snapshot_id, embedding_contract) DO UPDATE
                SET max_input_bytes = least({model}.snapshot_input_limits.max_input_bytes, EXCLUDED.max_input_bytes)
                RETURNING max_input_bytes""", (snapshot_id, embedding_contract, max_input_bytes))
            return row["max_input_bytes"]

    def member_publications(self, representation_ids: Collection[RepresentationId]
                            ) -> dict[RepresentationId, set[PublicationId]]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT m.representation_id, m.publication_id FROM {publication}.memberships m
                JOIN {publication}.manifests p ON p.publication_id = m.publication_id
                WHERE m.representation_id = ANY(%s) AND p.status NOT IN ('aborted', 'retired')""",
                                (list(representation_ids),))
        found: dict[RepresentationId, set[PublicationId]] = {}
        for row in rows:
            found.setdefault(row["representation_id"], set()).add(row["publication_id"])
        return found

    def unused_representations(self, representation_ids: Collection[RepresentationId]) -> set[RepresentationId]:
        return set(representation_ids) - set(self.member_publications(representation_ids))

    @contextmanager
    def write_guard(self, publication_id: PublicationId, fence: JobFence) -> Iterator[None]:
        with self._db.transaction() as conn:
            self._writable(conn, publication_id, fence)  # document row FOR SHARE, manifest FOR UPDATE, job fence
            yield

    def writable(self, publication_id: PublicationId, fence: JobFence | None = None) -> bool:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT m.status, d.deleted_at FROM {publication}.manifests m
                JOIN {documents}.documents d ON d.document_id = m.document_id WHERE m.publication_id = %s""",
                               (publication_id,))
            if row is None or row["deleted_at"] is not None or row["status"] in ("aborted", "retired"):
                return False
            if fence is not None:
                try:
                    verify_fence(self._db, conn, fence, self._clock())
                except StoreError:
                    return False
            return True

    def embedding_records(self, embedding_contract: str, representation_ids: Collection[RepresentationId]
                          ) -> dict[RepresentationId, EmbeddingRecord]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {model}.embedding_records
                WHERE embedding_contract = %s AND representation_id = ANY(%s)""",
                                (embedding_contract, list(representation_ids)))
        records = [EmbeddingRecord.model_validate(row["record"]) for row in rows]
        return {record.representation_id: record for record in records}

    def embedding_splits(self, embedding_contract: str, representation_ids: Collection[RepresentationId]
                         ) -> dict[RepresentationId, int | None]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT representation_id, split_bytes FROM {model}.embedding_records
                WHERE embedding_contract = %s AND representation_id = ANY(%s)""",
                                (embedding_contract, list(representation_ids)))
        return {row["representation_id"]: row["split_bytes"] for row in rows}

    def list_memberships(self, publication_id: PublicationId) -> list[RepresentationMembership]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {publication}.memberships WHERE publication_id = %s
                ORDER BY representation_id""", (publication_id,))
        return [RepresentationMembership.model_validate(row["record"]) for row in rows]

    def memberships_of(self, pairs: Collection[tuple[PublicationId, RepresentationId]]
                       ) -> dict[tuple[PublicationId, RepresentationId], RepresentationMembership]:
        pairs = list(pairs)
        if not pairs:
            return {}
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT m.record FROM {publication}.memberships m
                JOIN unnest(%s::text[], %s::text[]) AS p(publication_id, representation_id)
                  ON m.publication_id = p.publication_id AND m.representation_id = p.representation_id""",
                                ([pair[0] for pair in pairs], [pair[1] for pair in pairs]))
        members = [RepresentationMembership.model_validate(row["record"]) for row in rows]
        return {(member.publication_id, member.representation_id): member for member in members}

    def representations_of_kinds(self, publication_id: PublicationId, kinds: Collection[str]
                                 ) -> list[Representation]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT r.record FROM {publication}.memberships m
                JOIN {model}.representations r ON r.representation_id = m.representation_id
                WHERE m.publication_id = %s AND r.kind = ANY(%s) ORDER BY r.representation_id""",
                                (publication_id, [str(kind) for kind in kinds]))
        return [Representation.model_validate(row["record"]) for row in rows]

    def get_representations(self, representation_ids: Collection[RepresentationId]
                            ) -> dict[RepresentationId, Representation]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {model}.representations
                WHERE representation_id = ANY(%s)""", (list(representation_ids),))
        items = [Representation.model_validate(row["record"]) for row in rows]
        return {item.representation_id: item for item in items}

    def _check(self, conn, manifest: PublicationManifest) -> ComponentCheck:
        key = (manifest.document_id, manifest.generation)
        sealed = self._db.one(conn, """SELECT status = 'sealed' AS sealed FROM {model}.generations
            WHERE document_id = %s AND generation = %s""", key)
        missing = self._db.one(conn, """SELECT count(*) AS n FROM {model}.source_units u
            WHERE u.document_id = %s AND u.generation = %s AND NOT EXISTS (SELECT 1 FROM {model}.coverage c
              WHERE c.document_id = u.document_id AND c.generation = u.generation
                AND c.source_unit_id = u.source_unit_id)""", key)
        members = self._db.one(conn, """SELECT count(*) AS n FROM {publication}.memberships m
            JOIN {model}.representations r ON r.representation_id = m.representation_id
            WHERE m.publication_id = %s""", (manifest.publication_id,))
        datasets = self._db.one(conn, """SELECT g.table_count = (SELECT count(*) FROM {dataset}.datasets d
              WHERE d.document_id = g.document_id AND d.generation = g.generation
                AND d.status IN ('ready', 'failed')) AS complete
            FROM {dataset}.generations g WHERE g.document_id = %s AND g.generation = %s""", key)
        return ComponentCheck(bool(sealed and sealed["sealed"]), missing["n"], members["n"],
                              manifest.representation_count, unready_channels(manifest),
                              datasets_complete=bool(datasets and datasets["complete"]))

    def mark_ready(self, publication_id: PublicationId, fence: JobFence) -> PublicationManifest:
        with self._db.transaction() as conn:
            manifest = self._manifest(conn, publication_id)
            ensure_not_deleted(self._document(conn, manifest.document_id)["deleted_at"])
            manifest = self._manifest(conn, publication_id, "FOR UPDATE")
            verify_fence(self._db, conn, fence, self._clock())
            check_ready(manifest, self._check(conn, manifest))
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

    def discard(self, publication_id: PublicationId) -> PublicationManifest:
        with self._db.transaction() as conn:
            manifest = self._manifest(conn, publication_id, "FOR UPDATE")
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

    # --- read snapshots (4.4) ------------------------------------------------------------------------------

    def capture_snapshot(self, request_context: RequestContext, embedding_spaces: Sequence[EmbeddingSpace],
                         document_ids: Collection[DocumentId], expires_at: datetime | None,
                         accessible: Callable[[DocumentId], bool] | None = None) -> ReadSnapshot:
        from indexer.store.documents.postgres import PostgresDocumentStore

        documents = PostgresDocumentStore(self._db, clock=self._clock)
        with self._db.transaction() as conn:
            snapshot = ReadSnapshot(snapshot_id=SnapshotId(new_uuid7()), captured_at=self._clock(),
                                    request_context=request_context, embedding_spaces=list(embedding_spaces),
                                    expires_at=expires_at)
            self._db.run(conn, """INSERT INTO {publication}.snapshots (snapshot_id, captured_at, expires_at, record)
                VALUES (%s, %s, %s, %s)""", (snapshot.snapshot_id, snapshot.captured_at, expires_at,
                                             jsonb(snapshot.to_contract())))
            ids = sorted(set(document_ids))
            # The document and security rows stay as judged until the snapshot commits (4.4 upper bound).
            self._db.run(conn, "SELECT 1 FROM {documents}.documents WHERE document_id = ANY(%s) FOR SHARE", (ids,))
            self._db.run(conn, "SELECT 1 FROM {security}.states WHERE document_id = ANY(%s) FOR SHARE", (ids,))
            active = {row["document_id"]: row for row in self._db.all(conn, """SELECT document_id,
                active_generation, active_publication_id FROM {publication}.document_state
                WHERE document_id = ANY(%s) FOR SHARE""", (ids,))}
            for document_id in ids:
                record = documents.get_document(document_id)
                processing = documents.get_processing_state(document_id)
                if record is None or record.deleted_at is not None or processing is None:
                    continue
                if accessible is not None and not accessible(document_id):
                    continue  # judged again at the capture: the upper bound is this point's
                pointer = active.get(document_id)
                visibility = snapshot_visibility(record.document, pointer["active_generation"] if pointer else None,
                                                 processing.phase)
                self._db.run(conn, """INSERT INTO {publication}.snapshot_documents (snapshot_id, document_id,
                    publication_id, record) VALUES (%s, %s, %s, %s)""",
                             (snapshot.snapshot_id, document_id, pointer["active_publication_id"] if pointer else None,
                              jsonb(visibility.to_contract())))
            return snapshot

    def get_snapshot(self, snapshot_id: SnapshotId) -> ReadSnapshot | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, "SELECT record FROM {publication}.snapshots WHERE snapshot_id = %s",
                               (snapshot_id,))
        return check_snapshot(ReadSnapshot.model_validate(row["record"]) if row else None, self._clock())

    def snapshot_documents(self, snapshot_id: SnapshotId) -> list[SnapshotDocument]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT publication_id, record FROM {publication}.snapshot_documents
                WHERE snapshot_id = %s ORDER BY document_id""", (snapshot_id,))
        return [SnapshotDocument(DocumentVisibility.model_validate(row["record"]), row["publication_id"])
                for row in rows]

    def visible_generation(self, snapshot_id: SnapshotId, document_id: DocumentId) -> Generation | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT record FROM {publication}.snapshot_documents
                WHERE snapshot_id = %s AND document_id = %s""", (snapshot_id, document_id))
        return DocumentVisibility.model_validate(row["record"]).visible_generation if row else None

    # --- retention (4.6) -------------------------------------------------------------------------------------

    def retire_unreferenced(self, now: datetime) -> list[PublicationId]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT publication_id FROM {publication}.manifests m
                WHERE status = 'superseded' AND NOT EXISTS (
                  SELECT 1 FROM {publication}.snapshot_documents sd
                  JOIN {publication}.snapshots s ON s.snapshot_id = sd.snapshot_id
                  WHERE sd.publication_id = m.publication_id AND (s.expires_at IS NULL OR s.expires_at > %s))
                ORDER BY publication_id FOR UPDATE""", (now,))
            retired = []
            for row in rows:
                manifest = self._manifest(conn, row["publication_id"])
                self._save(conn, with_status(manifest, PublicationStatus.RETIRED, now))
                retired.append(manifest.publication_id)
            return retired

    def _drop_orphans(self, conn, document_id: DocumentId) -> list[RepresentationId]:
        rows = self._db.all(conn, """DELETE FROM {model}.representations r WHERE r.document_id = %s
            AND NOT EXISTS (SELECT 1 FROM {publication}.memberships m WHERE m.representation_id = r.representation_id)
            RETURNING representation_id""", (document_id,))
        return sorted(row["representation_id"] for row in rows)

    def release_publication(self, publication_id: PublicationId) -> list[RepresentationId]:
        with self._db.transaction() as conn:
            manifest = self._manifest(conn, publication_id, "FOR UPDATE")
            if manifest.status not in (PublicationStatus.RETIRED, PublicationStatus.ABORTED):
                raise store_error("INVALID_REQUEST", "only retired or aborted publications are released")
            self._db.run(conn, "DELETE FROM {publication}.memberships WHERE publication_id = %s", (publication_id,))
            return self._drop_orphans(conn, manifest.document_id)

    def remove_document(self, document_id: DocumentId) -> list[RepresentationId]:
        with self._db.transaction() as conn:
            if self._document(conn, document_id)["deleted_at"] is None:
                raise store_error("INVALID_REQUEST", "only a deleted document's representations are removed")
            self._db.run(conn, "DELETE FROM {publication}.memberships WHERE document_id = %s", (document_id,))
            return self._drop_orphans(conn, document_id)
