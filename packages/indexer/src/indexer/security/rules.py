"""Contract 3.13 security rules as pure functions (group 1 I-01; plan 2.2: only `security` derives them).

`derive_next_state` turns the current `DocumentSecurityState` of a document and one new assessment into
the state `SecurityStore.record_assessment` writes together with the assessment.

Terms used below
- effective classification: a succeeded assessment's classification; a (final) failure counts as
  `undetermined` (3.13 결합 1).
- needs approval: the approval-needed table row of the result alone (failed and `undetermined` always;
  `sensitive` when the owner has no `document_approval`).
"""
from collections.abc import Iterable
from datetime import datetime

from indexer.contract.common import Actor, Permission, permissions_for
from indexer.contract.ingestion import (
    ApprovalState,
    DocumentSecurityState,
    SecurityAssessment,
    SecurityClassification,
)
from indexer.contract.values import Completeness
from indexer.store.security.interface import identity_key

GENERAL, SENSITIVE, UNDETERMINED = (SecurityClassification.GENERAL, SecurityClassification.SENSITIVE,
                                    SecurityClassification.UNDETERMINED)
_RESTRICTIVENESS = {GENERAL: 0, UNDETERMINED: 1, SENSITIVE: 2}
SEARCHABLE = frozenset({ApprovalState.NOT_REQUIRED, ApprovalState.APPROVED})


def effective_classification(assessment: SecurityAssessment) -> SecurityClassification:
    return assessment.classification if assessment.execution_status == "succeeded" else UNDETERMINED


def most_restrictive(values: Iterable[SecurityClassification | None]) -> SecurityClassification | None:
    """3.13 결합 1: `general` < `undetermined` < `sensitive`; `None` (not assessed) is ignored."""
    present = [SecurityClassification(value) for value in values if value is not None]
    return max(present, key=_RESTRICTIVENESS.__getitem__) if present else None


def owner_can_approve(owner: Actor) -> bool:
    """`Document.owner.role` (upload-time role) has `document_approval` (contract 1.7, 3.13)."""
    return Permission.DOCUMENT_APPROVAL in permissions_for(owner)


def approval_needed(classification: SecurityClassification, owner: Actor) -> ApprovalState:
    """3.13 승인 필요 판정. `classification` is an effective classification (failure = `undetermined`).

    | result        | owner with document_approval | owner without (User) |
    | general       | not_required                 | not_required         |
    | sensitive     | not_required                 | pending              |
    | undetermined  | pending                      | pending              |
    | failed        | pending                      | pending              |
    """
    classification = SecurityClassification(classification)
    if classification == UNDETERMINED:
        return ApprovalState.PENDING
    if classification == SENSITIVE:
        return ApprovalState.NOT_REQUIRED if owner_can_approve(owner) else ApprovalState.PENDING
    return ApprovalState.NOT_REQUIRED


def item_keys(assessment: SecurityAssessment) -> set[tuple[str, str]]:
    return {identity_key(item) for item in assessment.target.items}


def derive_next_state(state: DocumentSecurityState, new: SecurityAssessment, owner: Actor, *, now: datetime, coverage: Completeness | None = None,
                      unpublished: bool = False) -> DocumentSecurityState:
    """The state to record with `new` (contract 3.13 #51, 분류 결합과 승인 유지), for a document no person has decided
    on (the store records nothing for a decided one). `coverage` replaces `assessment_coverage` when the caller knows
    it (otherwise it is kept). `state_version` and `updated_at` are set again by the store.

    A document record judges the whole document version: its classification replaces the earlier ones (rule 1's
    "never lowered by a part" is about parts), the approval table applies to it and it alone is the approval
    basis. A skipped record leaves a document without any assessment unassessed but processed:
    `not_required`, no classification.

    `unpublished` (a record of a generation that is not served yet): the approval is decided as for any record, so
    a restriction waits for its decision before the publication, but the `classification` the served generation is
    under is only made stricter, never relaxed, by a judgment of content that is not served; the record's own
    classification becomes the state's when its generation is published (`set_coverage`)."""
    if new.execution_status == "skipped":
        if state.approval_state != ApprovalState.NOT_EVALUATED:
            raise ValueError("an assessment is skipped only for a document without any")
        classification, approval, basis = None, ApprovalState.NOT_REQUIRED, []
    else:
        classification = effective_classification(new)
        approval, basis = approval_needed(classification, owner), [new.assessment_id]
    held = most_restrictive([state.classification, classification]) if unpublished else classification
    return DocumentSecurityState(
        classification=held, assessment_coverage=coverage or state.assessment_coverage,
        assessment_state=new.execution_status, latest_assessment_id=new.assessment_id, approval_state=approval,
        approval_basis_assessment_ids=basis, state_version=state.state_version, updated_at=now)


def is_searchable(state: DocumentSecurityState | None) -> bool:
    """Judgment 3 input (contract 4.9): `approval_state ∈ {not_required, approved}`."""
    return state is not None and state.approval_state in SEARCHABLE
