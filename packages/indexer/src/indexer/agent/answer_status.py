"""Answer status decision (contract 9.2): the first matching row, decided by code.

"Required goals" are the required top-level goals and their required sub-goals; an answer claim is required only
for the top-level goals (exploration sub-goals count by their verdict).
"""
from collections.abc import Collection, Sequence

from indexer.agent.ledger import Ledger
from indexer.contract.agent import GoalType, GoalVerdict
from indexer.contract.answer import AnswerStatus, Claim, ClaimSupport
from indexer.contract.common import GoalId


def decide(ledger: Ledger, claims: Sequence[Claim], *, out_of_scope_request: bool = False,
           incomplete: Collection[GoalId] = ()) -> AnswerStatus:
    """`incomplete`: top-level goals whose result the answer model got only in part (`answer.incomplete_goals`);
    they cannot be `answered`."""
    required = ledger.required_goals()
    top = [goal for goal in required if goal.parent_goal_id is None]
    supported = [claim for claim in claims if claim.support == ClaimSupport.SUPPORTED]
    if out_of_scope_request or (top and all(goal.goal_type == GoalType.OUT_OF_SCOPE for goal in top)):
        return AnswerStatus.OUT_OF_SCOPE
    if required and not set(incomplete) & {goal.goal_id for goal in top} and all(
            goal.verdict == GoalVerdict.SATISFIED for goal in required) and all(
            any(claim.goal_id == goal.goal_id for claim in supported) for goal in top) and all(
            claim.support == ClaimSupport.SUPPORTED for claim in claims
            if any(claim.goal_id == goal.goal_id for goal in required)):
        return AnswerStatus.ANSWERED
    if any(goal.verdict == GoalVerdict.AMBIGUOUS for goal in required):
        return AnswerStatus.AMBIGUOUS
    if any(goal.verdict == GoalVerdict.CONFLICTING for goal in required):
        return AnswerStatus.CONFLICTING
    if supported:
        return AnswerStatus.PARTIAL
    if required and all(goal.verdict == GoalVerdict.NOT_FOUND for goal in required):
        return AnswerStatus.NOT_FOUND
    return AnswerStatus.INDETERMINATE


def fact_check_verdict(ledger: Ledger, goal_id) -> str | None:
    goal = ledger.goals[goal_id]
    if goal.goal_type != GoalType.FACT_CHECK:
        return None
    stances = {entry.stance.value for item in ledger.evidence.values() for entry in item.assessments
               if entry.superseded_by is None and ledger.requirements.get(entry.requirement_id) is not None
               and ledger.requirements[entry.requirement_id].goal_id == goal_id}
    if goal.verdict == GoalVerdict.SATISFIED and "supports" in stances and "refutes" not in stances:
        return "consistent"
    if goal.verdict == GoalVerdict.SATISFIED and "refutes" in stances and "supports" not in stances:
        return "inconsistent"
    return "indeterminate"
