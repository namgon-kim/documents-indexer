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
from collections.abc import Callable, Iterable

from indexer.agent import markdown
from indexer.agent.citation_text import citation_numbers, orphaned_headings, units_of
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
    # The body is read into its tree and written again without the dependent claims. Spans are positions in the body
    # as the writer writes it; a body it would write differently cannot be separated safely (9.5.5).
    document = markdown.parse(answer.body)
    written, spans = document.write()
    if written != answer.body:  # an answer stored before: where its units are in the body as it was stored
        spans = document.locate(answer.body)
        if spans is None:
            return None
    units = units_of(document, answer.body, spans)
    silent = {unit.index for unit in units if unit.formatting}  # says nothing, so is never written

    def of(claim: Claim) -> set[int]:
        return {unit.index for unit in units for span in claim.body_spans
                if unit.start < span.end and span.start < unit.end}

    if any(not of(claim) for claim in dependent):
        return None
    claimed = set().union(*(of(claim) for claim in answer.claims)) if answer.claims else set()
    removed = set().union(*(of(claim) for claim in dependent)) if dependent else set()
    while True:  # what depended on them for its meaning goes too, and a heading over nothing, and the claims of both
        before = len(removed)
        removed = document.dependents(removed)
        removed |= orphaned_headings(units, claimed, removed)
        for claim in remaining:
            if of(claim) & removed:
                removed |= of(claim)
        written_now = document.write(removed)[1]  # a claim whose text the writer did not write goes too
        for claim in remaining:
            if any(index not in written_now and index not in removed and index not in silent for index in of(claim)):
                removed |= of(claim)
        if len(removed) == before:
            break
    dependent_ids |= {claim.claim_id for claim in remaining if of(claim) & removed}
    remaining = [claim for claim in remaining if claim.claim_id not in dependent_ids]
    if not remaining:
        return None
    used = [number for claim in remaining for number in claim.citation_numbers if number not in failing]
    removed_numbers = {citation.number for citation in answer.citations} - set(used)
    stays = [number for unit in units if unit.index not in removed and unit.index in claimed
             for number in citation_numbers(unit.marks)]
    if set(stays) & (removed_numbers | failing):
        return None
    order: dict[int, int] = {}
    for number in stays:
        order.setdefault(number, len(order) + 1)
    new_body, written = document.write(removed, order)
    claims, citations = [], []
    for claim in remaining:
        spans = [written[index] for index in sorted(of(claim)) if index in written]
        claims.append(claim.model_copy(update={
            "text": " ".join(new_body[start:end] for start, end in spans),
            "body_spans": [CharSpan(start=start, end=end) for start, end in spans],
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
