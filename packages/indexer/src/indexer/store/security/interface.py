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
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal, NamedTuple, Protocol

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId, SecurityAssessmentId
from indexer.contract.documents import Document
from indexer.contract.ingestion import (
    ApprovalState,
    DocumentSecurityState,
    SecurityAssessment,
    SecurityAssessmentMode,
    SecurityAssessmentSettings,
    SecurityAssessmentTarget,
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


def item_key(item: Any) -> ItemKey:
    """The target with its content (3.13 판별 여부 key): identity and content hash."""
    return (*identity_key(item), item.content_hash)


def item_lease_key(item: Any) -> str:
    """The lease key of one item (its target and content: `item_key`), within its document."""
    return canonical_hash({"lease": "item", "item": list(item_key(item))})


def document_lease_key(source_sha256: str) -> str:
    """The lease key of a document version's assessment (`document`/`disabled` modes, contract 3.13 #51): one lease
    per source file of the document, whatever its content units."""
    return canonical_hash({"lease": "document", "source_sha256": source_sha256})


def lease_keys(assessment: SecurityAssessment) -> list[str]:
    """The lease keys an assessment is written under: each item's (`content` mode), or its document version's."""
    if assessment.mode == SecurityAssessmentMode.CONTENT:
        return [item_lease_key(item) for item in assessment.target.items]
    if assessment.target.source_sha256 is None:
        raise store_error("INVALID_REQUEST", "a document assessment names the source file it judged")
    return [document_lease_key(assessment.target.source_sha256)]


def assessment_target_key(document_id: DocumentId, target: SecurityAssessmentTarget) -> str:
    """Lease key of one assessment target: the same document, generation and set of items share a lease.

    Items enter the key sorted by `item_key`, so callers that list the same items in another order share one
    lease and one model call. The target itself (and the content sent to the model) keeps the caller's order."""
    items = sorted(list(item_key(item)) for item in target.items)
    return canonical_hash({"document_id": document_id, "generation": target.generation, "items": items})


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
                           fencing_tokens: Sequence[int] | None, verify_token: Callable[[str, int], None],
                           leased: Callable[[str], bool]) -> bool:
    """Shared write rules. True when this assessment is already recorded (idempotent retry: no change).
    `verify_token(lease key, token)` and `leased(lease key)` read the assessment leases (`lease_keys`: the items'
    in the `content` mode, the document version's otherwise)."""
    if state is None:
        raise store_error("DOCUMENT_NOT_FOUND", "document has no security state")
    if same_or_conflict(existing, assessment, "security assessment"):
        return True
    ensure_not_deleted(deleted_at)
    keys = lease_keys(assessment)
    if fencing_tokens is not None:
        if len(fencing_tokens) != len(keys):
            raise store_error("INVALID_REQUEST", "an assessment carries the token of each lease it is written under")
        for key, token in zip(keys, fencing_tokens, strict=True):
            verify_token(key, token)
    elif assessment.trigger in WORKER_TRIGGERS:
        raise store_error("INVALID_REQUEST", "upload and reprocess assessments must carry the lease tokens")
    elif any(leased(key) for key in keys):
        raise store_error("STALE_WORKER", "an item of the assessment is leased; the write must carry its token")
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


# The state of one item in the records (3.13 판별 여부): `assessed` — a confirmed result for the same range, kind and
# content hash, or an approved failed / undetermined one; `recorded` — only results that do not make it assessed
# (a final failure, an undetermined result not approved): settled for the ingestion assessment, never provided;
# `none` — no result for it.
ItemState = Literal["assessed", "recorded", "none"]


class TargetResult(NamedTuple):
    """One recorded target item's result: the columns `item_states` reads instead of whole records."""
    range_key: str
    evidence_kind: str
    content_hash: str
    assessment_id: str
    execution_status: str
    classification: str | None


def item_states(keys: Sequence[ItemKey], results: Iterable[TargetResult], approved_ids: set[str]
                ) -> list[ItemState]:
    """The `ItemState` of each key from the recorded results of the candidate targets."""
    found: dict[ItemKey, list[TargetResult]] = {}
    for result in results:
        found.setdefault((result.range_key, str(result.evidence_kind), result.content_hash), []).append(result)
    states: list[ItemState] = []
    for key in keys:
        candidates = found.get(tuple(key), ())
        if any(assessed(candidate, approved_ids) for candidate in candidates):
            states.append("assessed")
        else:
            states.append("recorded" if candidates else "none")
    return states


def apply_decision(decision: SecurityDecision, existing: SecurityDecision | None,
                   state: DocumentSecurityState | None, deleted_at: datetime | None, now: datetime
                   ) -> DocumentSecurityState | None:
    """New state after a decision, or None for an idempotent retry of a recorded decision (3.13)."""
    if same_or_conflict(existing, decision, "security decision"):
        return None
    if state is None:
        raise store_error("DOCUMENT_NOT_FOUND", "document has no security state")
    if (deleted_at is not None or state.approval_state != ApprovalState.PENDING
            or state.state_version != decision.expected_state_version
            or sorted(decision.assessment_ids) != sorted(state.approval_basis_assessment_ids)):
        raise store_error("SECURITY_DECISION_STALE", "the decision does not match the current pending state")
    return next_version(state, now, approval_state=ApprovalState(decision.decision))


CONFIRMED = frozenset({SecurityClassification.GENERAL, SecurityClassification.SENSITIVE})


def assessed(result: TargetResult, approved_ids: set[str]) -> bool:
    """3.13 판별 여부 by one result: confirmed, or an approved failed / undetermined result."""
    return (result.execution_status == "succeeded" and result.classification in CONFIRMED) \
        or result.assessment_id in approved_ids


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
                          next_state: DocumentSecurityState, fencing_tokens: Sequence[int] | None = None
                          ) -> DocumentSecurityState:
        """Append the assessment and replace the state (`state_version` and `updated_at` set by the store). Each
        token (in target order) is checked, in the same transaction, against the lease of its item (module doc;
        #61 review N04, N06)."""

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

    def item_states(self, document_id: DocumentId, keys: Sequence[ItemKey]) -> list[ItemState]:
        """The `ItemState` of each target (`item_key`), in one read of the target and result columns (no whole
        records, no history walk)."""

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
