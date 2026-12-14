"""Contract 3.13 security rules as pure functions (group 1 I-01; plan 2.2: only `security` derives them).

`derive_next_state` turns the current `DocumentSecurityState`, the recorded history and one new assessment into
the state `SecurityStore.record_assessment` writes together with the assessment.

Terms used below
- effective classification: a succeeded assessment's classification; a (final) failure counts as
  `undetermined` (3.13 결합 1).
- item key: `(range key, evidence kind)` (`store.security.interface.identity_key`: the source range and, for a
  part of an element such as a table's row block, that part; never the content hash) — which target an item is.
  An assessment is *superseded* when a later one re-assessed every item key it covers (the content of those
  targets was replaced or re-assessed); parts of one element never supersede each other (#61 review R02). Superseded results stay in the history and
  keep their effect on the combined classification (rule 1 never lowers it), but are no longer grounds of
  the current approval (3.13 결합 4 "새 판별로 대체된 근거와 기존 이력은 구분").
- needs approval: the approval-needed table row of the result alone (failed and `undetermined` always;
  `sensitive` when the owner has no `document_approval`).
"""
from collections.abc import Iterable, Sequence
from datetime import datetime

from indexer.contract.common import Actor, Permission, permissions_for
from indexer.contract.ingestion import (
    ApprovalState,
    DocumentSecurityState,
    SecurityAssessment,
    SecurityAssessmentMode,
    SecurityClassification,
    SecurityDecision,
)
from indexer.contract.values import Completeness
from indexer.store.security.interface import identity_key, item_key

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


def needs_approval(assessment: SecurityAssessment, owner: Actor) -> bool:
    classification = effective_classification(assessment)
    return classification == UNDETERMINED or (classification == SENSITIVE and not owner_can_approve(owner))


def item_keys(assessment: SecurityAssessment) -> set[tuple[str, str]]:
    return {identity_key(item) for item in assessment.target.items}


def _item_hashes(assessment: SecurityAssessment) -> dict[tuple[str, str], str]:
    return {identity_key(item): item.content_hash for item in assessment.target.items}


def valid_assessments(ordered: Sequence[SecurityAssessment]) -> list[SecurityAssessment]:
    """Assessments not superseded by a later one (recording order): one pass from the latest record back, keeping
    the item keys already met, so each record's keys are read once (#61 review R07-1)."""
    valid, later = [], set()
    for assessment in reversed(ordered):
        keys = item_keys(assessment)
        if not keys <= later:
            valid.append(assessment)
        later |= keys
    valid.reverse()
    return valid


def changes_content_of(new: SecurityAssessment, basis: Iterable[SecurityAssessment]) -> bool:
    """True when `new` assessed a range and kind of the basis with another content hash (3.13 결합 3)."""
    new_hashes = _item_hashes(new)
    return any(key in new_hashes and new_hashes[key] != content_hash
               for assessment in basis for key, content_hash in _item_hashes(assessment).items())


def initial_settled(recorded: Sequence[SecurityAssessment], initial_item_keys: Iterable[tuple[str, str, str]]
                    ) -> bool:
    """3.13 최초 판별: every item fixed for the first assessment (`item_key`: target and content) has a final
    result in some record. Decided per item, so how the items were cut into model calls (batches, a resumed or
    partly retried call, duplicates sent once) never changes it (#61 review R01)."""
    expected = {tuple(key) for key in initial_item_keys}
    if not expected:
        raise ValueError("the first assessment needs at least one item")
    return expected <= {item_key(item) for assessment in recorded for item in assessment.target.items}


def _ids(assessments: Iterable[SecurityAssessment]) -> list[str]:
    return list(dict.fromkeys(assessment.assessment_id for assessment in assessments))


def derive_next_state(state: DocumentSecurityState, new: SecurityAssessment, history: Sequence[SecurityAssessment],
                      decisions: Sequence[SecurityDecision], owner: Actor, *, now: datetime,
                      initial_item_keys: Iterable[tuple[str, str, str]] | None = None,
                      coverage: Completeness | None = None, keep_approval: bool = False,
                      unpublished: bool = False) -> DocumentSecurityState:
    """The state to record with `new` (3.13 분류 결합과 승인 유지, 최초 판별).

    `history` holds the document's recorded assessments in recording order, without `new`. While the state is
    `not_evaluated`, `initial_item_keys` (`item_key` of every first-assessment item) must be given; approval stays
    `not_evaluated` until all of them are settled. `coverage` replaces
    `assessment_coverage` when the caller knows it (otherwise it is kept). `state_version` and `updated_at`
    are set again by the store.

    A `document`- or `disabled`-mode record (#51) follows `_document_state`; the rules below are the `content` mode's.

    `unpublished` (a `document` record of a generation that is not served yet): the approval is decided as for any
    record, so a restriction waits for its decision before the publication, but the `classification` the served
    generation is under is only made stricter, never relaxed, by a judgment of content that is not served; the
    record's own classification becomes the state's when its generation is published (`set_coverage`).

    `keep_approval` (a query-time or direct-read result, #61 review R04): the approval state and its basis stay
    as they are — a question never decides approval. Only a succeeded `general` result is recorded that way (it
    never raises the combined classification); any other result of a question is not recorded at all.
    """
    if keep_approval and (new.execution_status != "succeeded" or new.classification != GENERAL):
        raise ValueError("only a general result is recorded without deciding the approval")
    if new.mode != SecurityAssessmentMode.CONTENT:
        return _document_state(state, new, history, owner, now=now, coverage=coverage, unpublished=unpublished)
    ordered = [*history, new]
    valid = valid_assessments(ordered)
    combined = most_restrictive([state.classification, effective_classification(new)])
    approved_ids = {i for decision in decisions if decision.decision == "approved" for i in decision.assessment_ids}
    rejected_ids = {i for decision in decisions if decision.decision == "rejected" for i in decision.assessment_ids}
    needing = [assessment for assessment in valid if needs_approval(assessment, owner)]
    pending_basis = _ids([*needing, new])

    if keep_approval:
        if state.approval_state == ApprovalState.NOT_EVALUATED:
            raise ValueError("the first assessment of a document runs in ingestion")
        approval, basis = state.approval_state, list(state.approval_basis_assessment_ids)
    elif state.approval_state == ApprovalState.NOT_EVALUATED:
        if initial_item_keys is None:
            raise ValueError("a not_evaluated document is settled only by its first assessment (3.13 최초 판별)")
        if not initial_settled(ordered, initial_item_keys):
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


def _document_state(state: DocumentSecurityState, new: SecurityAssessment, history: Sequence[SecurityAssessment],
                    owner: Actor, *, now: datetime, coverage: Completeness | None,
                    unpublished: bool = False) -> DocumentSecurityState:
    """The state after a `document`- or `disabled`-mode record (contract 3.13 #51). A document record judges the
    whole document version: its classification replaces the earlier ones (rule 1's "never lowered by a part" is
    about parts) and it alone is the approval basis; the approval table and rules 2–4 apply to it. A skipped record
    leaves a document without any assessment unassessed but processed: `not_required`, no classification."""
    if new.execution_status == "skipped":
        if state.approval_state != ApprovalState.NOT_EVALUATED:
            raise ValueError("an assessment is skipped only for a document without any")
        classification, approval, basis = None, ApprovalState.NOT_REQUIRED, []
    else:
        classification = effective_classification(new)
        if state.approval_state == ApprovalState.NOT_EVALUATED:
            approval, basis = approval_needed(classification, owner), [new.assessment_id]
        elif state.approval_state == ApprovalState.REJECTED:
            # 3.13: a rejection stands for what it decided; a rejected document is not reprocessed (3.12)
            approval, basis = ApprovalState.REJECTED, list(state.approval_basis_assessment_ids)
        elif classification == UNDETERMINED:
            approval, basis = ApprovalState.PENDING, [new.assessment_id]  # rule 2
        elif state.assessment_state != "skipped" and _maintains(state, new, classification, history):
            approval, basis = state.approval_state, [new.assessment_id]  # rule 3: the new record replaces the basis
        else:
            approval, basis = approval_needed(classification, owner), [new.assessment_id]  # rule 4
    held = most_restrictive([state.classification, classification]) if unpublished else classification
    return DocumentSecurityState(
        classification=held, assessment_coverage=coverage or state.assessment_coverage,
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
