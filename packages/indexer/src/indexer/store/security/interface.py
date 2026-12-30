"""SecurityStore (contract 3.13, 4.5; plan F-03 security.*, F-04 assessment lease).

- Assessments, decisions and settings revisions are append-only records; the document's current
  `DocumentSecurityState` changes only together with a new record, by compare-and-swap on `state_version`.
- Deriving the next state from an assessment (classification combination, approval-need table, approval
  maintenance, initial settlement) is the `security` module's rule (plan 2.2). The caller passes the state it
  derived from `expected_state_version`; the store checks that version, the fencing token and `deleted_at`
  and writes the record and the state in one transaction.
- A decision is accepted only when the document is not deleted, `approval_state = pending`, and its
  `assessment_ids` and `expected_state_version` equal the current values (`SECURITY_DECISION_STALE`).
  Whether the decider holds `document_approval` is checked by `indexer.access` before the call.
- Concurrent assessments of the same item share one lease (`assessment_leases`, keyed by document and
  `item_lease_key`: the target and its content, the unit a record is reused by — #61 review N06): a caller
  assesses only the items whose leases it holds, whatever batch it composed, and waits for the others. A record
  carries the token of each of its items (`fencing_tokens`, in target order), checked in its write's transaction.
  Worker writes (`upload`, `reprocess`) must carry them. Any assessment of an item with a lease record
  (query-time and direct-read ones included) was run under that lease and must carry its current token too
  (`STALE_WORKER`): the tokens are optional in the contract only for unleased query-time writes, so omitting
  them never skips the check.
"""
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Protocol

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId, SecurityAssessmentId
from indexer.contract.documents import Document
from indexer.contract.ingestion import (
    ApprovalState,
    DocumentSecurityState,
    SecurityAssessment,
    SecurityAssessmentSettings,
    SecurityClassification,
    SecurityDecision,
)
from indexer.contract.values import AssessmentSubject, Completeness, CoverageGapReason, Page, SourceRange
from indexer.store.base import AccessPredicate, ensure_not_deleted, same_or_conflict
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence  # the fence `set_coverage` checks (re-used by `security`)
from indexer.store.lease import Leases

WORKER_TRIGGERS = frozenset({"upload", "reprocess"})
INITIAL_STATE_VERSION = 1
LIST_PENDING = "security.list_pending"


def source_range_key(source_range: SourceRange, subject: AssessmentSubject | None = None) -> str:
    """The key of an item's range (3.13 판별 여부: same range, kind and content hash): the source range with the
    fields without a value left out, so a location built with explicit `None` values and one that omits them are
    the same range, with the item's logical target (`AssessmentSubject`: an element or a part of it, a generated
    text, a unit label), so contents sharing a location — the paragraphs of a DOCX file, a table's row blocks, the
    document overview and a section summary made from the same element — are separate targets (#61 review R02,
    R02-1). The content hash is never part of it: it tells whether a target's content changed, not which target it
    is. The `targets.source_range_key` column holds this key."""
    value = source_range.model_dump(mode="json", exclude_none=True)
    if subject is not None:
        value = {"source_range": value, "subject": subject.model_dump(mode="json", exclude_none=True)}
    return canonical_hash(value)


ItemKey = tuple[str, str, str]  # (range key, evidence kind, content hash): one assessment target with its content


def identity_key(item: Any) -> tuple[str, str]:
    """Which target an item (`AssessmentItem`, `SecurityAssessmentTargetItem`) is: its range key and evidence kind."""
    return source_range_key(item.source_range, getattr(item, "subject", None)), str(item.evidence_kind)


def document_lease_key(source_sha256: str) -> str:
    """The lease key of a document version's assessment (`document`/`disabled` modes, contract 3.13 #51): one lease
    per source file of the document, whatever its content units."""
    return canonical_hash({"lease": "document", "source_sha256": source_sha256})


def lease_key_of(assessment: SecurityAssessment) -> str:
    """The lease an assessment is written under: its document version's."""
    if assessment.target.source_sha256 is None:
        raise store_error("INVALID_REQUEST", "a document assessment names the source file it judged")
    return document_lease_key(assessment.target.source_sha256)


# The states a person's decision left (3.13): the document is not assessed again, and only a person changes them.
DECIDED = frozenset({ApprovalState.APPROVED, ApprovalState.REJECTED})


def initial_state(now: datetime) -> DocumentSecurityState:
    """`not_evaluated` state created with the document (contract 3.13, plan F-03 creation operation)."""
    return DocumentSecurityState(
        classification=None,
        assessment_coverage=Completeness(state="unknown", reasons=[CoverageGapReason.NOT_CLASSIFIED]),
        assessment_state="pending", latest_assessment_id=None, approval_state=ApprovalState.NOT_EVALUATED,
        approval_basis_assessment_ids=[], state_version=INITIAL_STATE_VERSION, updated_at=now)


def check_assessment_write(assessment: SecurityAssessment, existing: SecurityAssessment | None,
                           state: DocumentSecurityState | None, deleted_at: datetime | None,
                           expected_state_version: int, next_state: DocumentSecurityState,
                           fencing_token: int | None, verify_token: Callable[[str, int], None]) -> bool:
    """Shared write rules. True when this assessment is already recorded (idempotent retry: no change).
    `verify_token(lease key, token)` checks the document version's assessment lease (`lease_key_of`)."""
    if state is None:
        raise store_error("DOCUMENT_NOT_FOUND", "document has no security state")
    if same_or_conflict(existing, assessment, "security assessment"):
        return True
    ensure_not_deleted(deleted_at)
    if state.approval_state in DECIDED:  # also a judgment that started before the decision
        raise store_error("SECURITY_ALREADY_DECIDED", "a decided document is not assessed again")
    key = lease_key_of(assessment)
    if fencing_token is None:
        raise store_error("INVALID_REQUEST", "an assessment carries the token of the lease it is written under")
    verify_token(key, fencing_token)
    if state.state_version != expected_state_version:
        raise store_error("STATE_VERSION_MISMATCH", "security state changed; derive the state again")
    if next_state.latest_assessment_id != assessment.assessment_id:
        raise store_error("INVALID_REQUEST", "next state must point at the recorded assessment")
    return False


def next_version(state: DocumentSecurityState, now: datetime, **changes) -> DocumentSecurityState:
    """Validated copy (`model_copy` alone would keep raw strings for enum fields)."""
    return DocumentSecurityState.model_validate(
        dict(state) | changes | {"state_version": state.state_version + 1, "updated_at": now})


def published_changes(state: DocumentSecurityState | None, coverage: Completeness,
                      classification: SecurityClassification | None, deleted_at: datetime | None) -> dict:
    """What publishing a generation changes in the state (3.13): its `assessment_coverage`, and with a
    `classification` — the one the generation's own document assessment gave — the `classification` the served
    generation is under. Empty when both already are the current values."""
    if state is None:
        raise store_error("DOCUMENT_NOT_FOUND", "document has no security state")
    if deleted_at is not None:
        raise store_error("DOCUMENT_NOT_FOUND", "document is deleted")
    changes: dict = {}
    if state.assessment_coverage.to_contract() != coverage.to_contract():
        changes["assessment_coverage"] = coverage
    if classification is not None and state.classification != classification:
        changes["classification"] = classification
    return changes


def apply_decision(decision: SecurityDecision, existing: SecurityDecision | None,
                   state: DocumentSecurityState | None, deleted_at: datetime | None, now: datetime
                   ) -> DocumentSecurityState | None:
    """New state after a decision, or None for an idempotent retry of a recorded decision (3.13)."""
    if same_or_conflict(existing, decision, "security decision"):
        return None
    if state is None:
        raise store_error("DOCUMENT_NOT_FOUND", "document has no security state")
    if (deleted_at is not None or state.approval_state not in DECIDED | {ApprovalState.PENDING}
            or state.approval_state == ApprovalState(decision.decision)
            or state.state_version != decision.expected_state_version
            or sorted(decision.assessment_ids) != sorted(state.approval_basis_assessment_ids)):
        raise store_error("SECURITY_DECISION_STALE", "the decision does not match the current state")
    return next_version(state, now, approval_state=ApprovalState(decision.decision))


def settings_revision(settings: SecurityAssessmentSettings, revision: int, now: datetime,
                      previous: SecurityAssessmentSettings | None = None
                      ) -> SecurityAssessmentSettings:
    """Every save changes `additional_instructions_version` (null when there are no additional instructions)."""
    version = str(revision) if settings.additional_instructions is not None else None
    if previous is not None:
        now = max(now, previous.updated_at + timedelta(microseconds=1))
    return settings.model_copy(update={"additional_instructions_version": version, "updated_at": now})


class SecurityStore(Protocol):
    assessment_leases: Leases

    def create_initial_state(self, document_id: DocumentId) -> DocumentSecurityState:
        """Creation operation (plan F-03); called by `registration.register_document`."""

    def record_assessment(self, assessment: SecurityAssessment, expected_state_version: int,
                          next_state: DocumentSecurityState, fencing_token: int | None = None
                          ) -> DocumentSecurityState:
        """Append the assessment and replace the state (`state_version` and `updated_at` set by the store). The token
        is checked, in the same transaction, against the document version's assessment lease."""

    def record_decision(self, decision: SecurityDecision) -> DocumentSecurityState: ...

    def set_coverage(self, document_id: DocumentId, coverage: Completeness, fence: JobFence,
                     classification: SecurityClassification | None = None) -> DocumentSecurityState:
        """Replace `assessment_coverage` — and `classification`, when given — with those of the generation the job
        publishes (3.13) under the job's fence (`STALE_WORKER` otherwise), in one locked transaction. A deleted document is
        `DOCUMENT_NOT_FOUND`."""

    def get_state(self, document_id: DocumentId) -> DocumentSecurityState | None: ...

    def list_assessments(self, document_id: DocumentId) -> list[SecurityAssessment]:
        """The document's assessment history in recording order (management path, 3.13)."""

    def get_assessment(self, assessment_id: SecurityAssessmentId) -> SecurityAssessment | None: ...

    def list_decisions(self, document_id: DocumentId) -> list[SecurityDecision]:
        """The document's decisions in recording order (management path; approval rules of 3.13)."""

    def skipped_documents(self) -> list[DocumentId]:
        """Non-deleted documents whose latest assessment is a skipped record (`assessment_state = skipped`, the
        `disabled` mode, contract 3.13 #51), in document id order."""

    def list_pending(self, access: AccessPredicate, cursor: str | None = None, limit: int = 100, *,
                     conditions: Any) -> Page[Document]:
        """Non-deleted documents waiting for approval that `access` accepts; the cursor is bound to
        `conditions` as in `DocumentStore.list_documents`."""

    def get_settings(self, *, lock: bool = False) -> SecurityAssessmentSettings | None:
        """The latest settings revision. `lock`: inside the caller's transaction, a read that waits for a settings
        save in progress and holds the next one off until the caller commits (PostgreSQL `SHARE` on the revisions,
        which a save's `SHARE ROW EXCLUSIVE` excludes) — so a decision made on the mode is never made on a mode being
        replaced (contract 3.13 #51 방식 전환)."""

    def put_settings(self, settings: SecurityAssessmentSettings, *, check_revision: bool = False,
                     expected_updated_at: datetime | None = None) -> SecurityAssessmentSettings: ...
