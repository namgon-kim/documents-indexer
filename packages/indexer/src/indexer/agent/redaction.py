"""Re-exposure of stored answers (contract 9.5; plan A-11). Every path that sends a stored `Answer` again — run
and conversation history, event replay, cancel responses and the conversation context of the next run — uses
`redact`. The stored answer and run record are never changed.

1. Each citation's evidence and each claim's dependencies are judged with the new request's context (document
   access with current values; deleted or expired evidence and content that fails the common pre-provision
   check fail too — `evidence_alive`, which follows the inputs of derived `query`/`calculate` results).
2. Claims that cite a failing citation, whose `dependency_document_ids` include an inaccessible document, or
   whose `dependency_evidence_ids` name evidence that is unknown, inaccessible or fails `evidence_alive` (an
   uncited prerequisite result or checked range included) are dependent claims. A claim stored without
   dependencies is judged by its citations only.
3. Without dependent claims every derived part (coverage, clarifications) is still filtered; only an answer with
   nothing restricted goes out unchanged.
4. Dependent claims leave with their spans, their citations, their step entries and the goals, coverage and
   clarifications that rest on them or on failing evidence; the remaining citations are renumbered and the
   claims' numbers and spans follow the new body.
5. Unsafe separation → `None`: a dependent claim without spans or overlapping another claim, a removed citation
   number still in the remaining body, or no claim left.
6. Nothing tells what was removed or why. 7. `answer_status` and verdicts are the stored judgment.
"""
import re
from collections.abc import Callable, Iterable

from indexer.agent.citation_text import citation_numbers, renumber
from indexer.contract.answer import Answer, Claim
from indexer.contract.common import DocumentId, EvidenceId
from indexer.contract.values import CharSpan, ElementRef, EvidenceRef, SourceRange

Allowed = Callable[[Iterable[DocumentId]], bool]


def _range_documents(item) -> set[str]:
    if isinstance(item, (ElementRef, SourceRange)):
        return {item.document_id}
    return set()


def external(answer: Answer) -> dict:
    """The external representation: internal dependency references are left out (9.4)."""
    data = answer.to_contract()
    for claim in data.get("claims", []):
        claim.pop("dependency_document_ids", None)
        claim.pop("dependency_evidence_ids", None)
    return data


def _overlaps(spans: list[CharSpan], others: list[CharSpan]) -> bool:
    return any(a.start < b.end and b.start < a.end for a in spans for b in others)


def _remove(body: str, intervals: list[tuple[int, int]]) -> tuple[str, Callable[[int], int]]:
    """Cut the intervals (and the whitespace that follows each) out of the body; return a position map."""
    widened = []
    for start, end in sorted(intervals):
        match = re.match(r"[ \t]*\n?", body[end:])
        widened.append((start, end + (match.end() if match else 0)))
    kept, cuts, position = [], [], 0
    for start, end in widened:
        start = max(start, position)
        kept.append(body[position:start])
        cuts.append((start, end))
        position = max(position, end)
    kept.append(body[position:])

    def moved(index: int) -> int:
        shift = sum(min(end, index) - start for start, end in cuts if start < index)
        return index - shift

    return "".join(kept), moved


def _documents(ref: EvidenceRef) -> set[DocumentId]:
    return set(ref.document_ids) | {doc for inner in ref.inputs or () for doc in _documents(inner)}


def redact(answer: Answer, allowed: Allowed, evidence_alive: Callable[[EvidenceRef], bool] = lambda ref: True,
           evidence_lookup: Callable[[EvidenceId], EvidenceRef | None] | None = None,
           drop: set[str] = frozenset()) -> Answer | None:
    """`evidence_lookup`: the run's ledger evidence by id (the immutable references a claim's
    `dependency_evidence_ids` and a clarification's candidates name; an id it does not know fails). Without a
    ledger (None) only citations and dependency documents are judged and clarification candidates are left out.
    `drop`: claims to leave out as dependent claims besides those the judgment finds (a cancelled run's partial
    answer keeps supported claims only, 8.5)."""
    lookup = evidence_lookup or (lambda evidence_id: None)
    checked: dict[str, bool] = {}

    def passes(ref: EvidenceRef | None) -> bool:
        if ref is None:
            return False
        if ref.content_hash not in checked:
            checked[ref.content_hash] = allowed(_documents(ref)) and evidence_alive(ref)
        return checked[ref.content_hash]

    failing = {citation.number for citation in answer.citations if not passes(citation.evidence_ref)}
    dependent: list[Claim] = []
    for claim in answer.claims:
        documents = claim.dependency_document_ids
        if claim.claim_id in drop or set(claim.citation_numbers) & failing or (
                documents is not None and not allowed(documents)) or evidence_lookup is not None and not all(
                passes(lookup(evidence_id)) for evidence_id in claim.dependency_evidence_ids or ()):
            dependent.append(claim)
    dependent_ids = {claim.claim_id for claim in dependent}
    remaining = [claim for claim in answer.claims if claim.claim_id not in dependent_ids]
    removed_goals = {claim.goal_id for claim in dependent}

    coverage = [report for report in answer.coverage
                if allowed({doc for item in report.checked_ranges for doc in _range_documents(item)}
                           | {doc for item in report.unconfirmed for doc in _range_documents(item.range)})]
    clarifications = []
    for clarification in answer.clarifications:
        if clarification.goal_id in removed_goals:
            continue
        candidates = [candidate for candidate in clarification.candidates
                      if all(passes(lookup(evidence_id)) for evidence_id in candidate.evidence_ids)]
        clarifications.append(clarification.model_copy(update={"candidates": candidates}))
    if not dependent and not failing and coverage == list(answer.coverage) and clarifications == list(
            answer.clarifications):
        return answer
    if not dependent and not failing:
        return Answer.model_validate({**answer.to_contract(), "coverage": [item.to_contract() for item in coverage],
                                      "clarifications": [item.to_contract() for item in clarifications]})

    if any(not claim.body_spans for claim in dependent) or any(
            _overlaps(claim.body_spans, other.body_spans) for claim in dependent for other in answer.claims
            if other.claim_id != claim.claim_id):
        return None
    if not remaining:
        return None
    body, moved = _remove(answer.body, [(span.start, span.end) for claim in dependent for span in claim.body_spans])
    used = [number for claim in remaining for number in claim.citation_numbers if number not in failing]
    removed_numbers = {citation.number for citation in answer.citations} - set(used)
    if set(citation_numbers(body)) & (removed_numbers | failing):
        return None
    order: dict[int, int] = {}
    for number in citation_numbers(body):
        if number not in removed_numbers and number not in order:
            order[number] = len(order) + 1
    new_body = renumber(body, order)
    claims, citations = [], []
    for claim in remaining:
        spans = []
        for span in claim.body_spans:
            start, end = moved(span.start), moved(span.end)
            text = renumber(body[start:end], order)
            new_start = len(renumber(body[:start], order))
            spans.append(CharSpan(start=new_start, end=new_start + len(text)))
        claims.append(claim.model_copy(update={
            "text": renumber(claim.text, order), "body_spans": spans,
            "citation_numbers": sorted({order[number] for number in claim.citation_numbers if number in order})}))
    for citation in answer.citations:
        if citation.number in order:
            citations.append(citation.model_copy(update={"number": order[citation.number]}))
    citations.sort(key=lambda item: item.number)
    steps = None
    if answer.steps is not None:
        steps = [step.model_copy(update={"claim_ids": [claim_id for claim_id in step.claim_ids
                                                       if claim_id not in dependent_ids]})
                 for step in answer.steps]
        steps = [step for step in steps if step.claim_ids] or None
    goals = [goal for goal in answer.goals if goal.goal_id not in removed_goals]
    data = {**answer.to_contract(), "body": new_body, "claims": [claim.to_contract() for claim in claims],
            "citations": [citation.to_contract() for citation in citations],
            "goals": [goal.to_contract() for goal in goals], "coverage": [item.to_contract() for item in coverage],
            "clarifications": [item.to_contract() for item in clarifications]}
    data.pop("steps", None)
    if steps is not None:
        data["steps"] = [step.to_contract() for step in steps]
    return Answer.model_validate(data)
