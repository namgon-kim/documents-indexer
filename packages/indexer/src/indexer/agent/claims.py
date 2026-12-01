"""Claims of an answer text (contract 9.4; structure 7.8; plan A-08 주장 단위 생성·검증 범위와 방식).

The answer model writes text with `[n]` citations only. The code splits the body into fact units (sentences,
list items, table rows, headings: `citation_text.split_units`); every unit with content becomes a claim, so no
fact stays outside `body_spans` — only formatting does. Each claim is verified by code against the ledger:

- no citation, a malformed or unknown citation, or a cited evidence that is no longer valid → `unsupported`;
- every quantity written in the claim is bound to the cited evidence with its unit and target (`binding`): a
  number that no cited evidence holds — a computed value without a `query` or `calculate` result — is
  `unsupported` (9.4: derived values come only from those results, `derived_from`), and so is a value the claim
  attaches to another target than the one the evidence binds it to; a target, negation or wording the code
  cannot settle is `unverifiable` — shared words alone never make a claim supported (`binding.worded`). `query`/`calculate` results are read from their immutable tool result (group keys, bucket
  labels, rows), not only from the bare values;
- the cited evidence must have been judged for a requirement (`supports`/`refutes` by the model's candidate
  judgment, or by code for query and calculation results): evidence judged `irrelevant` or never judged →
  `unsupported`; only `context` → `unverifiable`;
- cited `supports` and `refutes` of one requirement → `conflicting`;
- a derived value whose unit is unconfirmed → `unverifiable`.
These are the code checks of structure 7.8 (values, units and targets combined through the evidence the model
judged for the requirement, the calculation reference, the citation form); which claims additionally need a
model entailment check is a measured decision (plan 3장) and none is made here (no model call per claim), so a
relation the code cannot settle stays `unverifiable` and no claim is reported as model-verified.

Dependencies (9.4): the documents and evidence the claim actually rests on — cited evidence and the inputs of
derived results, the outputs of prerequisite goals it builds on and, for strict requirements, the documents of
the checked range. Search candidates that do not support the claim are not dependencies.
"""
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from indexer.agent.binding import bind, evidence_statements, quantities, worded
from indexer.agent.citation_text import (
    CITATION,
    Unit,
    citation_numbers,
    has_malformed_citation,
    strip_citations,
)
from indexer.agent.ledger import Ledger
from indexer.contract.agent import Stance
from indexer.contract.answer import ClaimSupport
from indexer.contract.common import DocumentId, EvidenceId, GoalId
from indexer.contract.values import EvidenceRef

Content = Callable[[EvidenceId], dict[str, Any] | None]


@dataclass
class Verified:
    unit: Unit
    support: ClaimSupport
    goal_id: GoalId | None
    numbers: list[int]  # prompt citation numbers
    evidence_ids: list[EvidenceId]
    derived_from: tuple[str, str] | None = None
    dependency_documents: list[DocumentId] = field(default_factory=list)
    dependency_evidence: list[EvidenceId] = field(default_factory=list)
    reason: str = ""


def top_goal(ledger: Ledger, goal_id: GoalId) -> GoalId:
    goal = ledger.goals[goal_id]
    while goal.parent_goal_id is not None:
        goal = ledger.goals[goal.parent_goal_id]
    return goal.goal_id


def verify(unit: Unit, mapping: dict[int, EvidenceId], ledger: Ledger, valid: set[EvidenceId],
           content: Content = lambda evidence_id: None) -> Verified:
    """`content`: the tool-result content of a cited `query`/`calculate` result (its value–target bindings)."""
    numbers = citation_numbers(unit.text)
    first_goal = next(iter(ledger.top_goals()), None)
    base = Verified(unit, ClaimSupport.UNSUPPORTED, first_goal.goal_id if first_goal else None, numbers, [])
    if not numbers or has_malformed_citation(unit.text):
        base.reason = "no valid citation"
        return base
    if any(number not in mapping for number in numbers):
        base.reason = "unknown citation"
        return base
    evidence_ids = list(dict.fromkeys(mapping[number] for number in numbers))
    base.evidence_ids = evidence_ids
    if any(evidence_id not in valid for evidence_id in evidence_ids):
        base.reason = "cited evidence is no longer valid"
        return base
    refs = [ledger.evidence[evidence_id].evidence_ref for evidence_id in evidence_ids]
    stances: dict[str, set[Stance]] = {}
    for evidence_id in evidence_ids:
        for entry in ledger.evidence[evidence_id].assessments:
            if entry.superseded_by is None:
                stances.setdefault(entry.requirement_id, set()).add(entry.stance)
    deciding = {requirement_id: found & {Stance.SUPPORTS, Stance.REFUTES} for requirement_id, found in stances.items()}
    deciding = {requirement_id: found for requirement_id, found in deciding.items() if found}
    if deciding:
        requirement_id = next(iter(deciding))
        base.goal_id = top_goal(ledger, ledger.requirements[requirement_id].goal_id)
    statements = [statement for evidence_id, ref in zip(evidence_ids, refs, strict=True)
                  for statement in evidence_statements(ref, content(evidence_id))]
    binding = bind(unit.text, statements)
    if binding.support == ClaimSupport.UNSUPPORTED:
        base.reason = binding.reason
        return base
    stated = bool(quantities(strip_citations(unit.text)))
    derived = next((ref for ref in refs if ref.kind in ("query_result", "calculation")), None)
    if derived is not None:
        base.derived_from = (derived.run_id, derived.tool_call_id)
    _dependencies(base, ledger, refs, deciding)
    if not deciding:
        if any(Stance.CONTEXT in found for found in stances.values()):
            base.support, base.reason = ClaimSupport.UNVERIFIABLE, "cited evidence is context only"
        else:
            base.reason = "cited evidence was not judged relevant"
        return base
    if any(found == {Stance.SUPPORTS, Stance.REFUTES} for found in deciding.values()):
        base.support = ClaimSupport.CONFLICTING
        return base
    if derived is not None and stated and any(value.unit_state == "unconfirmed" for value in derived.values or ()):
        base.support, base.reason = ClaimSupport.UNVERIFIABLE, "the derived value's unit is not confirmed"
        return base
    if binding.support is not None:
        base.support, base.reason = binding.support, binding.reason
        return base
    judged_for = [ledger.requirements[requirement_id] for requirement_id in deciding]
    context = [text for requirement in judged_for for text in (
        requirement.statement, ledger.goals[requirement.goal_id].statement,
        *(condition.value for condition in ledger.goals[requirement.goal_id].conditions))]
    if not worded(unit.text, [(ref, content(evidence_id)) for evidence_id, ref in zip(evidence_ids, refs, strict=True)],
                  context):
        base.support, base.reason = ClaimSupport.UNVERIFIABLE, "the claim's wording is not in the cited evidence"
        return base
    base.support = ClaimSupport.SUPPORTED
    return base


def _dependencies(claim: Verified, ledger: Ledger, refs: list[EvidenceRef], deciding: dict) -> None:
    documents = {doc for ref in refs for doc in ref.document_ids}
    for ref in refs:
        for inner in ref.inputs or ():
            documents |= set(inner.document_ids)
    evidence = list(claim.evidence_ids)
    for requirement_id in deciding:
        requirement = ledger.requirements[requirement_id]
        goal = ledger.goals[requirement.goal_id]
        for prerequisite in goal.depends_on:
            for output in ledger.goals[prerequisite].outputs:
                documents |= set(output.document_ids)
                evidence += [item for item in output.evidence_ids if item not in evidence]
        if requirement.strictness == "strict" and requirement.relevant_source is not None:
            documents |= {item.document_id for item in requirement.relevant_source.ranges}
    claim.dependency_documents = sorted(documents)
    claim.dependency_evidence = evidence


def has_citation(text: str) -> bool:
    return bool(CITATION.search(text))
