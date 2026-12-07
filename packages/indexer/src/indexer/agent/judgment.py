"""Requirement status (7.3), goal verdict (7.2 목표 판정 규칙) and goal outputs, decided by code from the
model's semantic judgments (`EvidenceAssessment`, `judged_by = model`) and the objective execution state.

Only evidence that is valid now counts: its documents still pass the access judgment (`valid`, computed by
the runtime from current values). Supporting evidence must be confirmed quality (`accepted`, `user_verified`);
degraded or unprocessed content is kept but does not establish a result (8.5: a reprocess request is noted).
"""
import unicodedata

from indexer.agent.ledger import Ledger
from indexer.contract.agent import (
    CheckState,
    EvidenceRequirement,
    Goal,
    GoalOutput,
    GoalType,
    GoalVerdict,
    RequirementStatus,
    ResultRef,
    Stance,
)
from indexer.contract.common import EvidenceId
from indexer.contract.enums import EXHAUSTIVE_CHECK_TYPES, CheckType
from indexer.contract.values import CoverageGapReason, QualityStatus

CONFIRMED_QUALITY = frozenset({QualityStatus.ACCEPTED, QualityStatus.USER_VERIFIED})
DONE = frozenset({CheckState.COMPLETED, CheckState.SUBSTITUTED})
OPEN = frozenset({CheckState.PENDING, CheckState.RUNNING, CheckState.AWAITING_CONTINUATION})


def exploring_document(required: list) -> bool:
    """A goal about whole documents is still reading them: its overview read, its document discovery search or a
    read of the sources the overview points at can still run. Its first supporting evidence does not settle it then
    (the evidence should come from the document's parts, not from whatever the first search ranked highest)."""
    return any(check.state in OPEN and (
        check.check_type == CheckType.OVERVIEW_READ
        or (check.check_type == CheckType.RANKED_SEARCH and "discover=document_overview" in (check.parameters.conditions or ()))
        or (check.check_type == CheckType.CONTENT_READ and (check.parameters.tool_input or {}).get("mode") == "elements"))
        for check in required)


def stances(ledger: Ledger, requirement: EvidenceRequirement, valid: set[EvidenceId],
            stance: Stance) -> list[EvidenceId]:
    found = []
    for evidence_id, item in ledger.evidence.items():
        if evidence_id not in valid or item.evidence_ref.quality_status not in CONFIRMED_QUALITY:
            continue
        if ledger.stance(evidence_id, requirement.requirement_id) == stance:
            found.append(evidence_id)
    return found


def _substituted(ledger: Ledger, check_id) -> bool:
    return any(other.substitutes_check_id == check_id and other.state in DONE for other in ledger.checks.values())


def _substitute_open(ledger: Ledger, check_id) -> bool:
    """A substitute of the check is registered and can still run (7.4 rule 3): the requirement is not decided
    unsupported before it ran."""
    return any(other.substitutes_check_id == check_id and other.state in (
        CheckState.PENDING, CheckState.RUNNING, CheckState.AWAITING_CONTINUATION) for other in ledger.checks.values())


def requirement_status(ledger: Ledger, requirement: EvidenceRequirement, valid: set[EvidenceId]) -> RequirementStatus:
    goal = ledger.goals[requirement.goal_id]
    supports = stances(ledger, requirement, valid, Stance.SUPPORTS)
    refutes = stances(ledger, requirement, valid, Stance.REFUTES)
    required = [check for check in ledger.checks_of(requirement.requirement_id) if check.necessity == "required"]
    if supports and refutes:
        return RequirementStatus.CONFLICTING
    coverage = requirement.coverage
    complete = all(axis.state == "complete" for axis in (coverage.scope, coverage.source_processing,
                                                          coverage.execution))
    results = _results(ledger, required, supports)
    if required:
        if requirement.strictness == "standard":
            if (results or (refutes and goal.goal_type == GoalType.FACT_CHECK)) and not exploring_document(required):
                return RequirementStatus.SATISFIED
            if supports:
                return RequirementStatus.PARTIAL
        else:
            whole = any(check.check_type in EXHAUSTIVE_CHECK_TYPES and check.state == CheckState.COMPLETED
                        for check in required)
            if results and complete and whole:
                return RequirementStatus.SATISFIED
            if refutes and goal.goal_type == GoalType.ABSENCE_PROOF:
                return RequirementStatus.SATISFIED  # a verified case refutes the absence claim (rule 5)
            if supports:
                return RequirementStatus.PARTIAL
        if any(check.state == CheckState.UNSUPPORTED and not _substituted(ledger, check.check_id)
               and not _substitute_open(ledger, check.check_id) for check in required):
            return RequirementStatus.UNSUPPORTED
    return RequirementStatus.UNCONFIRMED


def _results(ledger: Ledger, required: list, supports: list[EvidenceId]) -> list[EvidenceId]:
    """The supporting evidence that can satisfy the requirement: a requirement with a required calculation is
    answered only by a `calculate` result, one with a required structured query only by a `query` result (or a
    calculation over it) linked to it (`supports` is judged for this requirement); the table a search found for
    the plan cannot stand in for the result (7.3, 7.4). The result must come from a completed check: a result
    with an unconfirming warning (its check is `exhausted`) supports the requirement only partly."""
    methods = {check.check_type for check in required}
    if CheckType.CALCULATION in methods:
        kinds = {"calculation"}
    elif CheckType.STRUCTURED_QUERY in methods:
        kinds = {"query_result", "calculation"}
    else:
        return supports
    confirmed = {call_id for check in ledger.checks.values() if check.state in DONE
                 and check.check_type in (CheckType.STRUCTURED_QUERY, CheckType.CALCULATION)
                 for call_id in check.tool_call_ids}
    return [evidence_id for evidence_id in supports if ledger.evidence[evidence_id].evidence_ref.kind in kinds
            and ledger.evidence[evidence_id].tool_call_id in confirmed]


def ambiguous(goal: Goal) -> bool:
    """The goal analysis found the target or a condition undecidable (`Goal.history` change `ambiguity`, its
    options are the goal's candidates); a follow-up question resolves it in a new run (7.8)."""
    return any(entry.change == "ambiguity" for entry in goal.history)


def mentions(ref, label: str) -> bool:
    """The evidence names the candidate (NFKC, case-folded substring of its excerpt)."""
    return _fold(label) in _fold(ref.excerpt or "")


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def supported_candidates(ledger: Ledger, goal: Goal, evidence_ids: set[EvidenceId]) -> list[str]:
    """The goal's ambiguity candidates that its evidence names."""
    return [candidate.description for candidate in goal.candidates
            if any(mentions(ledger.evidence[evidence_id].evidence_ref, candidate.description)
                   for evidence_id in evidence_ids)]


def ambiguity_holds(ledger: Ledger, goal: Goal, evidence_ids: set[EvidenceId], *, settled: bool) -> bool:
    """An ambiguity of the goal analysis is a hypothesis made before any document was read (user decision,
    2026-12-03): it stands while the goal is still explored, and afterwards only when the goal's accessible
    evidence names at least two of its candidates. Otherwise the documents do not bear it out — e.g. the phrase
    names one column of a table — and the goal is judged on its evidence like any other."""
    if not ambiguous(goal):
        return False
    if not (settled or exploration_done(ledger, goal)):
        return True
    return len(supported_candidates(ledger, goal, evidence_ids)) >= 2


def exploration_done(ledger: Ledger, goal: Goal) -> bool:
    """No required check of the goal can still run (used to end a limited exploration of an ambiguity)."""
    return all(check.state not in (CheckState.PENDING, CheckState.RUNNING, CheckState.AWAITING_CONTINUATION)
               for requirement in ledger.requirements_of(goal.goal_id)
               for check in ledger.checks_of(requirement.requirement_id) if check.necessity == "required")


def goal_verdict(ledger: Ledger, goal: Goal, valid: set[EvidenceId], *, settled: bool,
                 evidence: set[EvidenceId] | None = None) -> GoalVerdict:
    """7.2 rules 1-7 in order. `settled`: no executable action remains for the goal (the limited exploration of
    an ambiguity is over). `evidence`: the goal's accessible evidence, which decides whether an analysis ambiguity
    holds (`ambiguity_holds`); without it the ambiguity always holds."""
    if goal.goal_type == GoalType.OUT_OF_SCOPE:
        return GoalVerdict.OUT_OF_SCOPE
    requirements = ledger.requirements_of(goal.goal_id)
    prerequisites = all(ledger.goals[other].verdict == GoalVerdict.SATISFIED or not ledger.goals[other].required
                        for other in goal.depends_on)
    held = ambiguous(goal) if evidence is None else ambiguity_holds(ledger, goal, evidence, settled=settled)
    is_ambiguous = held or any(CoverageGapReason.AMBIGUOUS_SCOPE in item.coverage.scope.reasons
                               for item in requirements)
    if requirements and prerequisites and not is_ambiguous and all(
            item.status == RequirementStatus.SATISFIED for item in requirements):
        return GoalVerdict.SATISFIED
    if is_ambiguous and (settled or exploration_done(ledger, goal)):
        return GoalVerdict.AMBIGUOUS
    if any(item.status == RequirementStatus.CONFLICTING for item in requirements):
        return GoalVerdict.CONFLICTING
    if any(item.status == RequirementStatus.UNSUPPORTED for item in requirements):
        return GoalVerdict.UNSUPPORTED
    unmet = [item for item in requirements if item.status != RequirementStatus.SATISFIED]
    if unmet and prerequisites and not is_ambiguous and all(_general_not_found(ledger, item, valid) for item in unmet):
        return GoalVerdict.NOT_FOUND
    return GoalVerdict.INSUFFICIENT


def _general_not_found(ledger: Ledger, requirement: EvidenceRequirement, valid: set[EvidenceId]) -> bool:
    """Rule 6: a standard requirement whose applicable methods all completed normally over a complete scope and
    source processing, with no supporting or deciding refuting evidence. A non-empty scope whose content checks
    all failed, were unsupported or were never registered does not qualify."""
    if requirement.strictness != "standard":
        return False
    if stances(ledger, requirement, valid, Stance.SUPPORTS) or stances(ledger, requirement, valid, Stance.REFUTES):
        return False
    coverage = requirement.coverage
    if any(axis.state != "complete" for axis in (coverage.scope, coverage.source_processing, coverage.execution)):
        return False
    content = [check for check in ledger.checks_of(requirement.requirement_id)
               if check.necessity == "required" and check.check_type.value != "scope_resolution"]
    empty_scope = requirement.relevant_source is not None and not requirement.relevant_source.ranges
    return empty_scope or any(check.state in DONE for check in content)


def goal_outputs(ledger: Ledger, goal: Goal, valid: set[EvidenceId]) -> list[GoalOutput]:
    """The goal's currently valid result (7.2 `GoalOutput`), from supporting evidence only."""
    evidence_ids: list[EvidenceId] = []
    for requirement in ledger.requirements_of(goal.goal_id):
        for evidence_id in stances(ledger, requirement, valid, Stance.SUPPORTS):
            if evidence_id not in evidence_ids:
                evidence_ids.append(evidence_id)
    if not evidence_ids:
        return []
    refs = [ledger.evidence[evidence_id].evidence_ref for evidence_id in evidence_ids]
    derived = [ref for ref in refs if ref.kind in ("query_result", "calculation")]
    values = [value for ref in (derived or refs) for value in ref.values or ()][:20]
    element_refs = [ref.element_ref for ref in refs if ref.element_ref is not None]
    documents = sorted({doc for ref in refs for doc in ref.document_ids})
    for requirement in ledger.requirements_of(goal.goal_id):
        if requirement.strictness == "strict" and requirement.relevant_source is not None:
            documents = sorted(set(documents) | {item.document_id for item in requirement.relevant_source.ranges})
    output = {"key": "result", "values": values, "element_refs": element_refs, "entity_ids": [],
              "evidence_ids": evidence_ids, "document_ids": documents}
    if derived:
        output["result_ref"] = ResultRef(run_id=derived[0].run_id, tool_call_id=derived[0].tool_call_id)
    return [GoalOutput(**output)]
