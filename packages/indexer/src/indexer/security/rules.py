"""Contract 3.13 security rules as pure functions (group 1 I-01; plan 2.2: only `security` derives them).

`derive_next_state` turns the current `DocumentSecurityState`, the recorded history and one new assessment into
the state `SecurityStore.record_assessment` writes together with the assessment.

Terms used below
- effective classification: a succeeded assessment's classification; a (final) failure counts as
  `undetermined` (3.13 결합 1).
- item key: `(source range, evidence kind)`; an assessment is *superseded* when a later one re-assessed every
  item key it covers (the content was replaced or re-assessed). Superseded results stay in the history and
  keep their effect on the combined classification (rule 1 never lowers it), but are no longer grounds of
  the current approval (3.13 결합 4 "새 판별로 대체된 근거와 기존 이력은 구분").
- needs approval: the approval-needed table row of the result alone (failed and `undetermined` always;
  `sensitive` when the owner has no `document_approval`).

Undecided case (left explicit, not invented): a document whose owner is unknown (`owner = null`, legacy
documents, contract 2.4) with a combined `general` result. Group 4 D-04 decided that failed, `undetermined`
and `sensitive` results of such documents wait for approval, and left open whether `general` needs a separate
approval. `approval_needed` raises `ApprovalRuleUndecided` for it, so nothing is recorded until D-04 decides.
"""
from collections.abc import Iterable, Sequence
from datetime import datetime

from indexer.contract.common import Actor, DocumentId, Permission, permissions_for
from indexer.contract.ingestion import (
    ApprovalState,
    DocumentSecurityState,
    SecurityAssessment,
    SecurityClassification,
    SecurityDecision,
)
from indexer.contract.values import Completeness
from indexer.store.security.interface import assessment_target_key, source_range_key

GENERAL, SENSITIVE, UNDETERMINED = (SecurityClassification.GENERAL, SecurityClassification.SENSITIVE,
                                    SecurityClassification.UNDETERMINED)
_RESTRICTIVENESS = {GENERAL: 0, UNDETERMINED: 1, SENSITIVE: 2}
SEARCHABLE = frozenset({ApprovalState.NOT_REQUIRED, ApprovalState.APPROVED})


class ApprovalRuleUndecided(Exception):
    """The approval-needed table has no decided row for this case (group 4 D-04: owner unknown, `general`)."""


def effective_classification(assessment: SecurityAssessment) -> SecurityClassification:
    return assessment.classification if assessment.execution_status == "succeeded" else UNDETERMINED


def most_restrictive(values: Iterable[SecurityClassification | None]) -> SecurityClassification | None:
    """3.13 결합 1: `general` < `undetermined` < `sensitive`; `None` (not assessed) is ignored."""
    present = [SecurityClassification(value) for value in values if value is not None]
    return max(present, key=_RESTRICTIVENESS.__getitem__) if present else None


def owner_can_approve(owner: Actor | None) -> bool:
    """`Document.owner.role` (upload-time role) has `document_approval` (contract 1.7, 3.13)."""
    return owner is not None and Permission.DOCUMENT_APPROVAL in permissions_for(owner)


def approval_needed(classification: SecurityClassification, owner: Actor | None) -> ApprovalState:
    """3.13 승인 필요 판정. `classification` is an effective classification (failure = `undetermined`).

    | result        | owner with document_approval | owner without (User) | owner unknown (D-04) |
    | general       | not_required                 | not_required         | undecided (raises)   |
    | sensitive     | not_required                 | pending              | pending              |
    | undetermined  | pending                      | pending              | pending              |
    | failed        | pending                      | pending              | pending              |
    """
    classification = SecurityClassification(classification)
    if classification == UNDETERMINED:
        return ApprovalState.PENDING
    if classification == SENSITIVE:
        return ApprovalState.NOT_REQUIRED if owner_can_approve(owner) else ApprovalState.PENDING
    if owner is None:
        raise ApprovalRuleUndecided("approval need of a general result for a document without a confirmed owner "
                                    "is not decided (group 4 D-04)")
    return ApprovalState.NOT_REQUIRED


def needs_approval(assessment: SecurityAssessment, owner: Actor | None) -> bool:
    classification = effective_classification(assessment)
    return classification == UNDETERMINED or (classification == SENSITIVE and not owner_can_approve(owner))


def item_keys(assessment: SecurityAssessment) -> set[tuple[str, str]]:
    return {(source_range_key(item.source_range), str(item.evidence_kind)) for item in assessment.target.items}


def _item_hashes(assessment: SecurityAssessment) -> dict[tuple[str, str], str]:
    return {(source_range_key(item.source_range), str(item.evidence_kind)): item.content_hash
            for item in assessment.target.items}


def valid_assessments(ordered: Sequence[SecurityAssessment]) -> list[SecurityAssessment]:
    """Assessments not superseded by a later one (recording order)."""
    valid = []
    for index, assessment in enumerate(ordered):
        later: set[tuple[str, str]] = set()
        for following in ordered[index + 1:]:
            later |= item_keys(following)
        if not item_keys(assessment) <= later:
            valid.append(assessment)
    return valid


def changes_content_of(new: SecurityAssessment, basis: Iterable[SecurityAssessment]) -> bool:
    """True when `new` assessed a range and kind of the basis with another content hash (3.13 결합 3)."""
    new_hashes = _item_hashes(new)
    return any(key in new_hashes and new_hashes[key] != content_hash
               for assessment in basis for key, content_hash in _item_hashes(assessment).items())


def initial_settled(document_id: DocumentId, recorded: Sequence[SecurityAssessment],
                    initial_target_keys: Iterable[str]) -> bool:
    """3.13 최초 판별: every processing unit fixed for the first assessment has a final result."""
    keys = {assessment_target_key(document_id, assessment.target) for assessment in recorded}
    expected = set(initial_target_keys)
    if not expected:
        raise ValueError("the first assessment needs at least one processing unit")
    return expected <= keys


def _ids(assessments: Iterable[SecurityAssessment]) -> list[str]:
    return list(dict.fromkeys(assessment.assessment_id for assessment in assessments))


def derive_next_state(state: DocumentSecurityState, new: SecurityAssessment, history: Sequence[SecurityAssessment],
                      decisions: Sequence[SecurityDecision], owner: Actor | None, *, now: datetime,
                      initial_target_keys: Iterable[str] | None = None,
                      coverage: Completeness | None = None) -> DocumentSecurityState:
    """The state to record with `new` (3.13 분류 결합과 승인 유지, 최초 판별).

    `history` holds the document's recorded assessments in recording order, without `new`. While the state is
    `not_evaluated`, `initial_target_keys` (assessment target keys of every first-assessment processing unit)
    must be given; approval stays `not_evaluated` until all of them are settled. `coverage` replaces
    `assessment_coverage` when the caller knows it (otherwise it is kept). `state_version` and `updated_at`
    are set again by the store.
    """
    ordered = [*history, new]
    valid = valid_assessments(ordered)
    combined = most_restrictive([state.classification, effective_classification(new)])
    approved_ids = {i for decision in decisions if decision.decision == "approved" for i in decision.assessment_ids}
    rejected_ids = {i for decision in decisions if decision.decision == "rejected" for i in decision.assessment_ids}
    needing = [assessment for assessment in valid if needs_approval(assessment, owner)]
    pending_basis = _ids([*needing, new])

    if state.approval_state == ApprovalState.NOT_EVALUATED:
        if initial_target_keys is None:
            raise ValueError("a not_evaluated document is settled only by its first assessment (3.13 최초 판별)")
        if not initial_settled(new.document_id, ordered, initial_target_keys):
            approval, basis = ApprovalState.NOT_EVALUATED, []
        elif any(effective_classification(a) == UNDETERMINED for a in valid):
            approval, basis = ApprovalState.PENDING, _ids(needing)  # rule 2 over the settled first assessment
        else:
            approval = approval_needed(combined, owner)
            basis = _ids(needing) if approval == ApprovalState.PENDING else _ids(valid)
    elif any(assessment.assessment_id in rejected_ids for assessment in valid):
        # A rejection is final for the results it decided (3.13): while they are still current grounds the
        # document stays rejected; only a new assessment replacing them can lift it.
        approval, basis = ApprovalState.REJECTED, list(state.approval_basis_assessment_ids)
    elif effective_classification(new) == UNDETERMINED:
        approval, basis = ApprovalState.PENDING, pending_basis  # rule 2
    elif _maintains(state, new, combined, history):
        approval = state.approval_state  # rule 3
        basis = _ids([*(a for a in history if a.assessment_id in state.approval_basis_assessment_ids), new])
    else:  # rule 4: re-apply the table; unapproved grounds still in force keep the restriction
        unresolved = [a for a in needing if a.assessment_id not in approved_ids and a is not new]
        if unresolved or approval_needed(combined, owner) == ApprovalState.PENDING:
            approval, basis = ApprovalState.PENDING, pending_basis
        else:
            approval, basis = ApprovalState.NOT_REQUIRED, _ids(valid)
    return DocumentSecurityState(
        classification=combined, assessment_coverage=coverage or state.assessment_coverage,
        assessment_state=new.execution_status, latest_assessment_id=new.assessment_id, approval_state=approval,
        approval_basis_assessment_ids=basis, state_version=state.state_version, updated_at=now)


def _maintains(state: DocumentSecurityState, new: SecurityAssessment, combined: SecurityClassification | None,
               history: Sequence[SecurityAssessment]) -> bool:
    """3.13 결합 3: success, the same combined classification, no new findings, and the security content of the
    current approval basis unchanged (unknown identity is not maintained)."""
    if new.execution_status != "succeeded" or new.findings or combined != state.classification:
        return False
    basis = [a for a in history if a.assessment_id in state.approval_basis_assessment_ids]
    if len(basis) != len(set(state.approval_basis_assessment_ids)):
        return False  # a basis record cannot be read: identity cannot be confirmed
    return not changes_content_of(new, basis)


def is_searchable(state: DocumentSecurityState | None) -> bool:
    """Judgment 3 input (contract 4.9): `approval_state ∈ {not_required, approved}`."""
    return state is not None and state.approval_state in SEARCHABLE
