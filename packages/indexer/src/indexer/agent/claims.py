"""Claims of an answer text (contract 9.4; structure 7.8; plan A-08 주장 단위 생성·검증 범위와 방식).

The answer model writes text with `[n]` citations only. The code splits the body into fact units (sentences,
list items, table rows, headings: `citation_text.split_units`); every unit with content becomes a claim, so no
fact stays outside `body_spans` — only formatting does. Each claim is verified by code against the ledger:

- no citation, a malformed or unknown citation, or a cited evidence that is no longer valid → `unsupported`;
- every number written in the claim must equal a value of the cited evidence (its typed values, `value × scale`,
  or a number of its excerpt): a number that no cited evidence holds — a computed value without a `query` or
  `calculate` result — is `unsupported` (9.4: derived values come only from those results, `derived_from`);
- the cited evidence must have been judged for a requirement (`supports`/`refutes` by the model's candidate
  judgment, or by code for query and calculation results): evidence judged `irrelevant` or never judged →
  `unsupported`; only `context` → `unverifiable`;
- cited `supports` and `refutes` of one requirement → `conflicting`;
- a derived value whose unit is unconfirmed → `unverifiable`.
These are the code checks of structure 7.8 (values, units and targets combined through the evidence the model
judged for the requirement, the calculation reference, the citation form); which claims additionally need a
model entailment check is a measured decision (plan 3장) and none is made here, so no claim is reported as
model-verified.

Dependencies (9.4): the documents and evidence the claim actually rests on — cited evidence and the inputs of
derived results, the outputs of prerequisite goals it builds on and, for strict requirements, the documents of
the checked range. Search candidates that do not support the claim are not dependencies.
"""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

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
from indexer.contract.values import EvidenceRef, ValueType

_NUMBER = re.compile(r"(?<![0-9A-Za-z.,])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?")
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+")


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


def _decimal(text: str) -> Decimal | None:
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


def claim_numbers(text: str) -> list[tuple[Decimal, bool]]:
    """Numbers stated in a claim (citation markers and list markers removed): (value, written as percent)."""
    cleaned = _LIST_MARKER.sub("", strip_citations(text))
    found = []
    for match in _NUMBER.finditer(cleaned):
        raw = match.group()
        percent = raw.endswith("%")
        value = _decimal(raw.rstrip("%"))
        if value is not None:
            found.append((value, percent))
    return found


def evidence_numbers(ref: EvidenceRef) -> set[Decimal]:
    found: set[Decimal] = set()
    for value in ref.values or ():
        if value.value_type in (ValueType.TEXT, ValueType.BOOLEAN, ValueType.EMPTY) or value.value is None:
            continue
        number = _decimal(str(value.value))
        if number is None:
            continue
        scale = value.scale or Decimal(1)
        found |= {number, number * scale}
        if value.value_type == ValueType.PERCENT:
            found.add(number * 100)
        if value.raw:
            raw = _decimal(value.raw.rstrip("%"))
            if raw is not None:
                found.add(raw)
    for match in _NUMBER.finditer(ref.excerpt or ""):
        number = _decimal(match.group().rstrip("%"))
        if number is not None:
            found.add(number)
    return {number.normalize() for number in found}


def _matches(claimed: tuple[Decimal, bool], numbers: set[Decimal]) -> bool:
    value, percent = claimed
    candidates = {value.normalize()}
    if percent:
        candidates.add((value / 100).normalize())
    return bool(candidates & numbers)


def top_goal(ledger: Ledger, goal_id: GoalId) -> GoalId:
    goal = ledger.goals[goal_id]
    while goal.parent_goal_id is not None:
        goal = ledger.goals[goal.parent_goal_id]
    return goal.goal_id


def verify(unit: Unit, mapping: dict[int, EvidenceId], ledger: Ledger, valid: set[EvidenceId]) -> Verified:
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
    numbers_held = set().union(*(evidence_numbers(ref) for ref in refs)) if refs else set()
    stated = claim_numbers(unit.text)
    if any(not _matches(claimed, numbers_held) for claimed in stated):
        base.reason = "a stated number is not a value of the cited evidence"
        return base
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
