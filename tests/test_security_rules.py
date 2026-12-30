"""Contract 3.13 security rules (group 1 I-01): approval table, combination, an undecided document."""
import pytest
from indexer.contract.common import Actor
from indexer.security.rules import (
    approval_needed,
    derive_next_state,
    effective_classification,
    most_restrictive,
)
from indexer.store.security.interface import initial_state

from tests.support.store_data import TS, assessment

ADMIN = Actor(actor_type="user", user_id="a", role="admin")
MANAGER = Actor(actor_type="user", user_id="m", role="manager")
USER = Actor(actor_type="user", user_id="u", role="user")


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


def test_3_13_combination_is_most_restrictive_and_failure_is_undetermined():
    assert most_restrictive(["general", "undetermined"]) == "undetermined"
    assert most_restrictive(["sensitive", "undetermined", None]) == "sensitive"
    assert most_restrictive([None]) is None
    assert effective_classification(assessment("a1", status="failed")) == "undetermined"


def later(state, new, owner=USER):
    return derive_next_state(state, new, owner, now=TS)


def first(owner, result="general"):
    """The state after a document's first judgment."""
    new = assessment("a1", status="failed") if result == "failed" else assessment("a1", classification=result)
    return later(initial_state(TS), new, owner)


@pytest.mark.parametrize(("owner", "result", "approval", "classification"), [
    (USER, "general", "not_required", "general"),
    (USER, "sensitive", "pending", "sensitive"),
    (ADMIN, "sensitive", "not_required", "sensitive"),
    (ADMIN, "undetermined", "pending", "undetermined"),
    (MANAGER, "failed", "pending", "undetermined"),
])
def test_3_13_the_first_judgment_decides_the_approval(owner, result, approval, classification):
    state = first(owner, result)
    assert (state.approval_state, state.classification) == (approval, classification)
    assert state.approval_basis_assessment_ids == ["a1"]


def test_3_13_rule2_failure_or_undetermined_always_waits():
    state = later(first(ADMIN), assessment("b1", classification="undetermined", trigger="reprocess"), ADMIN)
    assert state.approval_state == "pending" and state.approval_basis_assessment_ids == ["b1"]


def test_3_13_an_unpublished_judgment_never_relaxes_the_served_classification():
    state = first(ADMIN, "sensitive")
    new = assessment("b1", classification="general", trigger="reprocess")
    held = derive_next_state(state, new, ADMIN, now=TS, unpublished=True)
    assert held.classification == "sensitive"
    assert later(state, new, ADMIN).classification == "general"
