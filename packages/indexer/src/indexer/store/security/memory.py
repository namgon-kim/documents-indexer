"""In-memory SecurityStore."""
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from indexer.contract.common import DocumentId, SecurityAssessmentId
from indexer.contract.documents import Document
from indexer.contract.ingestion import (
    DocumentSecurityState,
    SecurityAssessment,
    SecurityAssessmentSettings,
    SecurityDecision,
)
from indexer.contract.placeholders import EvidenceKind
from indexer.contract.values import Page, SourceRange
from indexer.store import document_events
from indexer.store.base import AccessPredicate, Clock, MemoryDatabase, utc_now
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence
from indexer.store.jobs.memory import verify_fence
from indexer.store.lease import MemoryLeases
from indexer.store.security.interface import (
    LIST_PENDING,
    apply_decision,
    assessed,
    assessment_target_key,
    check_assessment_write,
    initial_state,
    next_version,
    settings_revision,
    source_range_key,
    widened_coverage,
)

DOCUMENTS = "documents.documents"
STATES = "security.states"
ASSESSMENTS = "security.assessments"
DECISIONS = "security.decisions"
SETTINGS = "security.settings_revisions"


class MemorySecurityStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock
        self.assessment_leases = MemoryLeases(db, "security.assessment_leases", create_missing=True, clock=clock)

    def _deleted_at(self, document_id: DocumentId):
        row = self._db.table(DOCUMENTS).get(document_id)
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        return row.deleted_at

    def create_initial_state(self, document_id: DocumentId) -> DocumentSecurityState:
        with self._db.transaction():
            self._deleted_at(document_id)
            states = self._db.table(STATES)
            if document_id not in states:
                states[document_id] = initial_state(self._clock())
            return states[document_id]

    def record_assessment(self, assessment: SecurityAssessment, expected_state_version: int,
                          next_state: DocumentSecurityState, fencing_token: int | None = None
                          ) -> DocumentSecurityState:
        document_id = assessment.document_id
        key = (document_id, assessment_target_key(document_id, assessment.target))
        with self._db.transaction():
            state = self._db.table(STATES).get(document_id)
            if check_assessment_write(assessment, self._db.table(ASSESSMENTS).get(assessment.assessment_id), state,
                                      self._deleted_at(document_id), expected_state_version, next_state,
                                      fencing_token, lambda token: self.assessment_leases.verify(key, token),
                                      lambda: self.assessment_leases.current(key) is not None):
                return state
            self._db.table(ASSESSMENTS)[assessment.assessment_id] = assessment
            new_state = next_version(next_state.model_copy(update={"state_version": state.state_version}),
                                     self._clock())
            self._db.table(STATES)[document_id] = new_state
            document_events.append_memory(self._db, document_id, "document.security",
                                          document_events.security_data(state, new_state), self._clock())
            return new_state

    def record_decision(self, decision: SecurityDecision) -> DocumentSecurityState:
        with self._db.transaction():
            state = self._db.table(STATES).get(decision.document_id)
            new_state = apply_decision(decision, self._db.table(DECISIONS).get(decision.decision_id), state,
                                       self._deleted_at(decision.document_id), self._clock())
            if new_state is None:
                return state
            self._db.table(DECISIONS)[decision.decision_id] = decision
            self._db.table(STATES)[decision.document_id] = new_state
            document_events.append_memory(self._db, decision.document_id, "document.security",
                                          document_events.security_data(state, new_state), self._clock())
            return new_state

    def widen_coverage(self, document_id: DocumentId, unconfirmed: Sequence[SourceRange], fence: JobFence
                       ) -> DocumentSecurityState:
        with self._db.transaction():
            deleted_at = self._deleted_at(document_id)
            state = self._db.table(STATES).get(document_id)
            verify_fence(self._db, fence, self._clock())
            coverage = widened_coverage(state, unconfirmed, deleted_at)
            if coverage is None:
                return state
            state = next_version(state, self._clock(), assessment_coverage=coverage)
            self._db.table(STATES)[document_id] = state
            return state

    def get_state(self, document_id: DocumentId) -> DocumentSecurityState | None:
        with self._db.transaction():
            return self._db.table(STATES).get(document_id)

    def list_assessments(self, document_id: DocumentId) -> list[SecurityAssessment]:
        with self._db.transaction():
            return [item for item in self._db.table(ASSESSMENTS).values() if item.document_id == document_id]

    def get_assessment(self, assessment_id: SecurityAssessmentId) -> SecurityAssessment | None:
        with self._db.transaction():
            return self._db.table(ASSESSMENTS).get(assessment_id)

    def list_decisions(self, document_id: DocumentId) -> list[SecurityDecision]:
        with self._db.transaction():
            return [item for item in self._db.table(DECISIONS).values() if item.document_id == document_id]

    def is_assessed(self, document_id: DocumentId, source_range: SourceRange, evidence_kind: EvidenceKind,
                    content_hash: str) -> bool:
        range_key = source_range_key(source_range)
        with self._db.transaction():
            candidates = [assessment for assessment in self._db.table(ASSESSMENTS).values()
                          if assessment.document_id == document_id and any(
                              source_range_key(item.source_range) == range_key and item.evidence_kind == evidence_kind
                              and item.content_hash == content_hash for item in assessment.target.items)]
            approved = {assessment_id for decision in self._db.table(DECISIONS).values()
                        if decision.decision == "approved" for assessment_id in decision.assessment_ids}
            return assessed(candidates, approved)

    def list_pending(self, access: AccessPredicate, cursor: str | None = None, limit: int = 100, *,
                     conditions: Any) -> Page[Document]:
        from indexer.store.documents.memory import MemoryDocumentStore

        documents = MemoryDocumentStore(self._db, clock=self._clock)
        return documents.list_documents(lambda document: document.security.approval_state == "pending"
                                        and access(document), cursor, limit, conditions=conditions,
                                        operation=LIST_PENDING)

    def get_settings(self) -> SecurityAssessmentSettings | None:
        with self._db.transaction():
            revisions = self._db.table(SETTINGS)
            return revisions[max(revisions)] if revisions else None

    def put_settings(self, settings: SecurityAssessmentSettings, *, check_revision: bool = False,
                     expected_updated_at: datetime | None = None) -> SecurityAssessmentSettings:
        with self._db.transaction():
            revisions = self._db.table(SETTINGS)
            revision = max(revisions, default=0) + 1
            previous = revisions.get(revision - 1)
            if check_revision and (previous.updated_at if previous else None) != expected_updated_at:
                raise store_error("STATE_VERSION_MISMATCH", "assessment settings changed; read them again")
            revisions[revision] = settings_revision(settings, revision, self._clock(), previous)
            return revisions[revision]
