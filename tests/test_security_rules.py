"""Contract 3.13 security rules (group 1 I-01): approval table, combination, first settlement, maintenance."""
import pytest
from indexer.contract.common import Actor
from indexer.contract.ingestion import ApprovalState
from indexer.security.rules import (
    ApprovalRuleUndecided,
    approval_needed,
    derive_next_state,
    effective_classification,
    most_restrictive,
)
from indexer.store.security.interface import assessment_target_key, initial_state

from tests.support.store_data import TS, assessment, decision

ADMIN = Actor(actor_type="user", user_id="a", role="admin")
MANAGER = Actor(actor_type="user", user_id="m", role="manager")
USER = Actor(actor_type="user", user_id="u", role="user")
H1, H2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64


@pytest.mark.parametrize(("result", "approver", "user"), [
    ("general", "not_required", "not_required"),
    ("sensitive", "not_required", "pending"),
    ("undetermined", "pending", "pending"),
    ("failed", "pending", "pending"),
])
@pytest.mark.parametrize("owner_kind", ["admin", "manager", "user"])
def test_3_13_approval_needed_table(result, approver, user, owner_kind):
    owner = {"admin": ADMIN, "manager": MANAGER, "user": USER}[owner_kind]
    recorded = assessment("a1", status="failed") if result == "failed" else assessment("a1", classification=result)
    expected = user if owner_kind == "user" else approver
    assert approval_needed(effective_classification(recorded), owner) == expected


def test_3_13_unknown_owner_decided_rows_and_undecided_general():
    """Group 4 D-04: an unknown owner's failed / undetermined / sensitive results wait; `general` is undecided."""
    for classification in ("sensitive", "undetermined"):
        assert approval_needed(classification, None) == ApprovalState.PENDING
    with pytest.raises(ApprovalRuleUndecided):
        approval_needed("general", None)


def test_3_13_combination_is_most_restrictive_and_failure_is_undetermined():
    assert most_restrictive(["general", "undetermined"]) == "undetermined"
    assert most_restrictive(["sensitive", "undetermined", None]) == "sensitive"
    assert most_restrictive([None]) is None
    assert effective_classification(assessment("a1", status="failed")) == "undetermined"


def settled(owner, *results, previous=None):
    """Record the first assessment of one unit per result; return the final state and history."""
    state, history = previous or (initial_state(TS), [])
    for index, result in enumerate(results):
        new = (assessment(f"a{index + 1}", status="failed", unit=f"u{index + 1}") if result == "failed" else
               assessment(f"a{index + 1}", classification=result, unit=f"u{index + 1}"))
        keys = [assessment_target_key("d1", assessment(f"k{i}", unit=f"u{i + 1}").target) for i in range(len(results))]
        state = derive_next_state(state, new, history, [], owner, now=TS, initial_target_keys=keys)
        state = state.model_copy(update={"state_version": state.state_version + 1})
        history = [*history, new]
    return state, history


def test_3_13_first_assessment_settles_only_after_every_unit():
    state, history = initial_state(TS), []
    keys = [assessment_target_key("d1", assessment("k", unit=unit).target) for unit in ("u1", "u2", "u3")]
    for index, unit in enumerate(("u1", "u2")):
        new = assessment(f"a{index}", unit=unit)
        state = derive_next_state(state, new, history, [], USER, now=TS, initial_target_keys=keys)
        history.append(new)
        assert state.approval_state == "not_evaluated" and state.approval_basis_assessment_ids == []
    final = assessment("a3", status="failed", unit="u3")
    state = derive_next_state(state, final, history, [], USER, now=TS, initial_target_keys=keys)
    assert state.approval_state == "pending" and state.classification == "undetermined"
    assert state.approval_basis_assessment_ids == ["a3"]
    with pytest.raises(ValueError):
        derive_next_state(initial_state(TS), assessment("a9"), [], [], USER, now=TS)


@pytest.mark.parametrize(("owner", "results", "approval", "classification"), [
    (USER, ("general", "general"), "not_required", "general"),
    (USER, ("general", "sensitive"), "pending", "sensitive"),
    (ADMIN, ("general", "sensitive"), "not_required", "sensitive"),
    (ADMIN, ("sensitive", "undetermined"), "pending", "sensitive"),  # failure/undetermined first (rule 2)
    (MANAGER, ("general", "failed"), "pending", "undetermined"),
])
def test_3_13_first_settlement_combines_all_units(owner, results, approval, classification):
    state, _ = settled(owner, *results)
    assert (state.approval_state, state.classification) == (approval, classification)


def test_3_13_unknown_owner_first_settlement():
    assert settled(None, "general", "sensitive")[0].approval_state == "pending"
    with pytest.raises(ApprovalRuleUndecided):
        settled(None, "general", "general")


def later(state, history, new, owner=USER, decisions=()):
    return derive_next_state(state, new, history, list(decisions), owner, now=TS)


def test_3_13_rule1_partial_result_never_lowers_classification():
    state, history = settled(ADMIN, "sensitive")
    state = later(state, history, assessment("b1", classification="general", unit="u9", trigger="query"), ADMIN)
    assert state.classification == "sensitive" and state.approval_state == "not_required"


def test_3_13_rule2_failure_or_undetermined_always_waits():
    state, history = settled(ADMIN, "general")
    state = later(state, history, assessment("b1", classification="undetermined", unit="u2", trigger="query"), ADMIN)
    assert state.approval_state == "pending" and state.approval_basis_assessment_ids == ["b1"]


def approved_sensitive_user_document():
    state, history = settled(USER, "sensitive")
    assert state.approval_state == "pending"
    return state.model_copy(update={"approval_state": ApprovalState.APPROVED}), history, [decision(assessment_ids=["a1"])]


def test_3_13_rule3_approval_is_kept_for_unchanged_content():
    state, history, decisions = approved_sensitive_user_document()
    new = assessment("b1", classification="general", unit="u2", trigger="query")
    nxt = later(state, history, new, decisions=decisions)
    assert nxt.approval_state == "approved" and nxt.approval_basis_assessment_ids == ["a1", "b1"]
    assert nxt.classification == "sensitive"  # approval does not change the classification


def test_3_13_rule4_new_findings_or_changed_content_need_reapproval():
    state, history, decisions = approved_sensitive_user_document()
    finding = {"category": "c", "reason": "r", "source_locations": [], "confidence": None,
               "provenance": {"origin": "model_generated", "confidence": None}}
    base = assessment("b1", classification="sensitive", unit="u2", trigger="query")
    with_finding = type(base).model_validate(base.model_dump() | {"findings": [finding]})
    assert later(state, history, with_finding, decisions=decisions).approval_state == "pending"
    changed = assessment("b2", classification="sensitive", unit="u1", content_hash=H2, trigger="reprocess")
    nxt = later(state, history, changed, decisions=decisions)
    assert nxt.approval_state == "pending" and "b2" in nxt.approval_basis_assessment_ids


def test_3_13_rule4_unapproved_failure_is_not_released_by_other_ranges():
    state, history = settled(USER, "failed")
    assert state.approval_state == "pending"
    nxt = later(state, history, assessment("b1", classification="general", unit="u2", trigger="query"), USER)
    assert nxt.approval_state == "pending" and "a1" in nxt.approval_basis_assessment_ids
    # The same failed range re-assessed with new content and a general result: rule 4 re-applies the table.
    replaced = assessment("b2", classification="general", unit="u1", content_hash=H2, trigger="reprocess")
    assert later(state, history, replaced, ADMIN).approval_state == "pending"  # combined stays undetermined


def test_3_13_rejection_holds_while_its_grounds_are_current():
    state, history = settled(USER, "sensitive")
    rejected = state.model_copy(update={"approval_state": ApprovalState.REJECTED})
    decisions = [decision(assessment_ids=["a1"], verdict="rejected")]
    nxt = later(rejected, history, assessment("b1", classification="general", unit="u2", trigger="query"),
                decisions=decisions)
    assert nxt.approval_state == "rejected"


def test_3_13_approved_failure_is_not_turned_pending_by_reassessing_other_content():
    state, history = settled(USER, "failed")
    approved = state.model_copy(update={"approval_state": ApprovalState.APPROVED})
    nxt = later(approved, history, assessment("b1", classification="general", unit="u2", trigger="query"),
                decisions=[decision(assessment_ids=["a1"])])
    assert nxt.approval_state == "approved" and nxt.classification == "undetermined"
