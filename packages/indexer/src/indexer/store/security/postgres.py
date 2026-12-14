"""PostgreSQL SecurityStore (schema `security`; reads `documents.documents.deleted_at`)."""
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from indexer.contract.common import DocumentId, SecurityAssessmentId
from indexer.contract.documents import Document
from indexer.contract.ingestion import (
    DocumentSecurityState,
    SecurityAssessment,
    SecurityAssessmentSettings,
    SecurityClassification,
    SecurityDecision,
)
from indexer.contract.values import Completeness, Page
from indexer.store import document_events
from indexer.store.base import AccessPredicate, Clock, utc_now
from indexer.store.db import Database, jsonb
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence
from indexer.store.jobs.postgres import verify_fence
from indexer.store.lease import LeaseTable, PostgresLeases
from indexer.store.security.interface import (
    LIST_PENDING,
    ItemKey,
    ItemState,
    TargetResult,
    apply_decision,
    assessment_target_key,
    check_assessment_write,
    identity_key,
    initial_state,
    item_states,
    next_version,
    published_changes,
    settings_revision,
)

ASSESSMENT_LEASES = LeaseTable("{security}.assessment_leases", ("document_id", "target_key"), create_missing=True)


def read_state(db: Database, conn, document_id: str, *, lock: str = "") -> DocumentSecurityState | None:
    row = db.one(conn, f"SELECT * FROM {{security}}.states WHERE document_id = %s {lock}", (document_id,))
    if row is None:
        return None
    return DocumentSecurityState.model_validate({
        "classification": row["classification"], "assessment_coverage": row["assessment_coverage"],
        "assessment_state": row["assessment_state"], "latest_assessment_id": row["latest_assessment_id"],
        "approval_state": row["approval_state"],
        "approval_basis_assessment_ids": row["approval_basis_assessment_ids"],
        "state_version": row["state_version"], "updated_at": row["updated_at"]})


def write_state(db: Database, conn, document_id: str, state: DocumentSecurityState, *, insert: bool = False) -> None:
    data = state.model_dump(mode="json")
    values = (data["classification"], jsonb(state.assessment_coverage.to_contract()), data["assessment_state"],
              data["latest_assessment_id"], data["approval_state"], jsonb(data["approval_basis_assessment_ids"]),
              state.state_version, state.updated_at, document_id)
    if insert:
        db.run(conn, """INSERT INTO {security}.states (classification, assessment_coverage, assessment_state,
            latest_assessment_id, approval_state, approval_basis_assessment_ids, state_version, updated_at,
            document_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (document_id) DO NOTHING""", values)
    else:
        db.run(conn, """UPDATE {security}.states SET classification = %s, assessment_coverage = %s,
            assessment_state = %s, latest_assessment_id = %s, approval_state = %s,
            approval_basis_assessment_ids = %s, state_version = %s, updated_at = %s WHERE document_id = %s""",
               values)


class PostgresSecurityStore:
    def __init__(self, db: Database, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock
        self.assessment_leases = PostgresLeases(db, ASSESSMENT_LEASES, clock=clock)

    def _deleted_at(self, conn, document_id: str):
        # Shared lock: deletion (UPDATE of the document row) waits for this write and vice versa.
        row = self._db.one(conn, "SELECT deleted_at FROM {documents}.documents WHERE document_id = %s FOR SHARE",
                           (document_id,))
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        return row["deleted_at"]

    def _assessment(self, conn, assessment_id: str) -> SecurityAssessment | None:
        row = self._db.one(conn, "SELECT record FROM {security}.assessments WHERE assessment_id = %s",
                           (assessment_id,))
        return SecurityAssessment.model_validate(row["record"]) if row else None

    def create_initial_state(self, document_id: DocumentId) -> DocumentSecurityState:
        with self._db.transaction() as conn:
            self._deleted_at(conn, document_id)
            # Insert-or-keep: a concurrent registration of the same document finds the row and returns it.
            write_state(self._db, conn, document_id, initial_state(self._clock()), insert=True)
            return read_state(self._db, conn, document_id)

    def record_assessment(self, assessment: SecurityAssessment, expected_state_version: int,
                          next_state: DocumentSecurityState, fencing_tokens: Sequence[int] | None = None
                          ) -> DocumentSecurityState:
        document_id = assessment.document_id
        target_key = assessment_target_key(document_id, assessment.target)
        with self._db.transaction() as conn:
            deleted_at = self._deleted_at(conn, document_id)
            state = read_state(self._db, conn, document_id, lock="FOR UPDATE")
            if check_assessment_write(
                    assessment, self._assessment(conn, assessment.assessment_id), state, deleted_at,
                    expected_state_version, next_state, fencing_tokens,
                    lambda key, token: self.assessment_leases.verify(conn, (document_id, key), token),
                    lambda key: self.assessment_leases.current((document_id, key)) is not None):
                return state
            self._db.run(conn, """INSERT INTO {security}.assessments (assessment_id, document_id, target_key,
                execution_status, classification, record, assessed_at) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                         (assessment.assessment_id, document_id, target_key, assessment.execution_status,
                          assessment.classification and assessment.classification.value,
                          jsonb(assessment.to_contract()), assessment.assessed_at))
            for index, item in enumerate(assessment.target.items):
                self._db.run(conn, """INSERT INTO {security}.targets (assessment_id, item_index, document_id,
                    source_range_key, evidence_kind, content_hash) VALUES (%s, %s, %s, %s, %s, %s)""",
                             (assessment.assessment_id, index, document_id, identity_key(item)[0],
                              item.evidence_kind, item.content_hash))
            new_state = next_version(next_state.model_copy(update={"state_version": state.state_version}),
                                     self._clock())
            write_state(self._db, conn, document_id, new_state)
            document_events.append_postgres(self._db, conn, document_id, "document.security",
                                            document_events.security_data(state, new_state), self._clock())
            return new_state

    def set_coverage(self, document_id: DocumentId, coverage: Completeness, fence: JobFence,
                     classification: SecurityClassification | None = None) -> DocumentSecurityState:
        with self._db.transaction() as conn:
            deleted_at = self._deleted_at(conn, document_id)
            state = read_state(self._db, conn, document_id, lock="FOR UPDATE")
            verify_fence(self._db, conn, fence, self._clock())
            changes = published_changes(state, coverage, classification, deleted_at)
            if not changes:
                return state
            state = next_version(state, self._clock(), **changes)
            write_state(self._db, conn, document_id, state)
            return state

    def record_decision(self, decision: SecurityDecision) -> DocumentSecurityState:
        with self._db.transaction() as conn:
            deleted_at = self._deleted_at(conn, decision.document_id)
            state = read_state(self._db, conn, decision.document_id, lock="FOR UPDATE")
            row = self._db.one(conn, "SELECT record FROM {security}.decisions WHERE decision_id = %s",
                               (decision.decision_id,))
            existing = SecurityDecision.model_validate(row["record"]) if row else None
            new_state = apply_decision(decision, existing, state, deleted_at, self._clock())
            if new_state is None:
                return state
            self._db.run(conn, """INSERT INTO {security}.decisions (decision_id, document_id, decision, record,
                decided_at) VALUES (%s, %s, %s, %s, %s)""",
                         (decision.decision_id, decision.document_id, decision.decision,
                          jsonb(decision.to_contract()), decision.decided_at))
            for assessment_id in decision.assessment_ids:
                self._db.run(conn, """INSERT INTO {security}.decision_assessments (decision_id, assessment_id)
                    VALUES (%s, %s)""", (decision.decision_id, assessment_id))
            write_state(self._db, conn, decision.document_id, new_state)
            document_events.append_postgres(self._db, conn, decision.document_id, "document.security",
                                            document_events.security_data(state, new_state), self._clock())
            return new_state

    def get_state(self, document_id: DocumentId) -> DocumentSecurityState | None:
        with self._db.transaction() as conn:
            return read_state(self._db, conn, document_id)

    def list_assessments(self, document_id: DocumentId) -> list[SecurityAssessment]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {security}.assessments WHERE document_id = %s
                ORDER BY recorded_seq""", (document_id,))
            return [SecurityAssessment.model_validate(row["record"]) for row in rows]

    def get_assessment(self, assessment_id: SecurityAssessmentId) -> SecurityAssessment | None:
        with self._db.transaction() as conn:
            return self._assessment(conn, assessment_id)

    def list_decisions(self, document_id: DocumentId) -> list[SecurityDecision]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {security}.decisions WHERE document_id = %s
                ORDER BY decided_at, decision_id""", (document_id,))
            return [SecurityDecision.model_validate(row["record"]) for row in rows]

    def item_states(self, document_id: DocumentId, keys: Sequence[ItemKey]) -> list[ItemState]:
        if not keys:
            return []
        ranges = sorted({range_key for range_key, _, _ in keys})
        hashes = sorted({content_hash for _, _, content_hash in keys})
        with self._db.transaction() as conn:
            # the target and result columns only (`targets_lookup` index), never whole records
            rows = self._db.all(conn, """SELECT t.source_range_key, t.evidence_kind, t.content_hash, a.assessment_id,
                    a.execution_status, a.classification,
                    EXISTS (SELECT 1 FROM {security}.decision_assessments da
                            JOIN {security}.decisions d ON d.decision_id = da.decision_id
                            WHERE da.assessment_id = a.assessment_id AND d.decision = 'approved') AS approved
                FROM {security}.targets t JOIN {security}.assessments a ON a.assessment_id = t.assessment_id
                WHERE t.document_id = %s AND t.source_range_key = ANY(%s) AND t.content_hash = ANY(%s)""",
                                (document_id, ranges, hashes))
            results = [TargetResult(row["source_range_key"], row["evidence_kind"], row["content_hash"],
                                    row["assessment_id"], row["execution_status"], row["classification"])
                       for row in rows]
            return item_states(keys, results, {row["assessment_id"] for row in rows if row["approved"]})

    def skipped_documents(self) -> list[DocumentId]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT s.document_id FROM {security}.states s
                JOIN {documents}.documents d ON d.document_id = s.document_id
                WHERE s.assessment_state = 'skipped' AND d.deleted_at IS NULL ORDER BY s.document_id""")
            return [row["document_id"] for row in rows]

    def list_pending(self, access: AccessPredicate, cursor: str | None = None, limit: int = 100, *,
                     conditions: Any) -> Page[Document]:
        from indexer.store.documents.postgres import PostgresDocumentStore

        documents = PostgresDocumentStore(self._db, clock=self._clock)
        return documents.list_documents(lambda document: document.security.approval_state == "pending"
                                        and access(document), cursor, limit, conditions=conditions,
                                        operation=LIST_PENDING)

    def get_settings(self, *, lock: bool = False) -> SecurityAssessmentSettings | None:
        with self._db.transaction() as conn:
            if lock:
                self._db.run(conn, "LOCK TABLE {security}.settings_revisions IN SHARE MODE")
            row = self._db.one(conn, "SELECT record FROM {security}.settings_revisions ORDER BY revision DESC LIMIT 1")
            return SecurityAssessmentSettings.model_validate(row["record"]) if row else None

    def put_settings(self, settings: SecurityAssessmentSettings, *, check_revision: bool = False,
                     expected_updated_at: datetime | None = None) -> SecurityAssessmentSettings:
        with self._db.transaction() as conn:
            self._db.run(conn, "LOCK TABLE {security}.settings_revisions IN SHARE ROW EXCLUSIVE MODE")
            row = self._db.one(conn, "SELECT revision, record FROM {security}.settings_revisions "
                                     "ORDER BY revision DESC LIMIT 1")
            previous = SecurityAssessmentSettings.model_validate(row["record"]) if row else None
            if check_revision and (previous.updated_at if previous else None) != expected_updated_at:
                raise store_error("STATE_VERSION_MISMATCH", "assessment settings changed; read them again")
            revision = row["revision"] + 1 if row else 1
            saved = settings_revision(settings, revision, self._clock(), previous)
            self._db.run(conn, """INSERT INTO {security}.settings_revisions (revision, record, updated_at)
                VALUES (%s, %s, %s)""", (revision, jsonb(saved.to_contract()), saved.updated_at))
            return saved
