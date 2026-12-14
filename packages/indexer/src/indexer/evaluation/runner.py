"""The variants of a retrieval evaluation over one session, and its report.

A variant is a choice the search tool offers (`SearchInput.channels`, `rerank`): lexical only, lexical + dense
(`hybrid`), each with reranking off or on. Every variant runs every case on the session's one read snapshot.

Two measurements, never mixed (every number is the one `metrics` defines, over the cases it names):
- `overall` of a variant: all cases, each as that variant's search served it — what the variant is worth in
  operation, a fallback to a weaker search included;
- `comparison`: the variants side by side on the same cases — the cases every variant ran as requested — so a
  difference between variants is the variants', not another set of cases.

What a case's search really ran against what the variant names is one classification (`execution`), the same for
every step:
- `completed`: every requested step ran;
- `not_applicable`: nothing to apply it to (no document indexed in a dense space, no candidate to rerank);
- `partial`: a step ran for part of its targets (a channel or a space failed beside one that worked);
- `failed`: a requested step did not run (a failed or missing channel or space, a skipped or failed reranking).
A variant in which no case `completed` is not what it names, and stops the evaluation.

A case whose evidence could not be read from the store even in its smallest piece (`Unreadable`) is listed under
`unreadable_cases` with the number of its evidences that could not be judged: its score in `overall` is a lower
bound (kept: that is what was measured), and it is not in the `comparison`.

Before any search, every case is resolved against the stored metadata of its documents (`documents`): the place it
names must exist in the document, and what the place is becomes the source unit a hit is placed by. A case that
does not fit stops the evaluation (all of them listed); a case on a document the requester cannot read stays as it
is, can never be found, and is listed under `unresolved_cases`.

The report keeps what two runs need to be compared — the snapshot's documents and generations, the requester's
context, the embedding spaces, the models each variant really used and its channels — and no content: no query,
excerpt or cell text; only ids and ranks of what was provided.
"""
import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from indexer.evaluation.cases import Case
from indexer.evaluation.documents import resolve_cases
from indexer.evaluation.location import Content, evidence_matches, locates
from indexer.evaluation.metrics import score_hits, summarize
from indexer.evaluation.session import EvaluationError, EvaluationSession, ModelUseLog, SearchCall, Unreadable

LEXICAL, DENSE = "lexical", "dense"
# in the order of what they say about a case's search: each is worse than the one before
COMPLETED, NOT_APPLICABLE, PARTIAL, FAILED = "completed", "not_applicable", "partial", "failed"
ORDER = (COMPLETED, NOT_APPLICABLE, PARTIAL, FAILED)
COMPARABLE = (COMPLETED, NOT_APPLICABLE)  # the case's result is what the variant names


@dataclass(frozen=True)
class Variant:
    channels: tuple[str, ...]
    rerank: bool

    @property
    def name(self) -> str:
        return ("hybrid" if DENSE in self.channels else "lexical") + ("+rerank" if self.rerank else "")


def variants(channels: str, rerank: str) -> list[Variant]:
    """`channels`: lexical | hybrid | all; `rerank`: off | on | both."""
    wanted = {"lexical": [(LEXICAL,)], "hybrid": [(LEXICAL, DENSE)], "all": [(LEXICAL,), (LEXICAL, DENSE)]}[channels]
    reranks = {"off": [False], "on": [True], "both": [False, True]}[rerank]
    return [Variant(item, flag) for item in wanted for flag in reranks]


def case_key(cases: Sequence[Case]) -> str:
    """A fingerprint of the cases (their content is not in the report), to tell reports of other cases apart."""
    data = [[case.case_id, case.query, case.group, [item.key() for item in case.evidence]] for case in cases]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()[:16]


def _channel(outcomes: Sequence[str]) -> str:
    """One channel's runs (one per embedding space for the dense channel) as a status."""
    worked = any(outcome in ("ok", "empty") for outcome in outcomes)
    broken = any(outcome == "error" for outcome in outcomes)
    if not outcomes or (broken and not worked and "partial" not in outcomes):
        return FAILED
    if broken or "partial" in outcomes:
        return PARTIAL
    return COMPLETED if worked else NOT_APPLICABLE


def execution(variant: Variant, call: SearchCall) -> tuple[str, str | None]:
    """The status of a case's search against the variant (module doc) and, unless `completed`, why."""
    steps: list[tuple[str, str]] = []
    for channel in variant.channels:
        outcomes = [item["outcome"] for item in call.channels_used if item["channel"] == channel]
        status = _channel(outcomes)
        steps.append((status, f"the {channel} channel: {status.replace('_', ' ')}"))
    if variant.rerank:
        if call.counts.get("reranked_count") is not None:
            steps.append((COMPLETED, ""))
        elif not call.counts.get("retrieved_count"):
            steps.append((NOT_APPLICABLE, "reranking: no candidate to rerank"))
        else:
            steps.append((FAILED, "reranking: the model failed" if call.rerank_failed else "reranking: skipped"))
    status, reason = max(steps, key=lambda step: ORDER.index(step[0]))
    return status, None if status == COMPLETED else reason


def score_case(case: Case, call: SearchCall, content: Content) -> tuple[dict[str, Any], int]:
    """The case's scores and how many of its evidences could not be judged against some hit (`Unreadable`: neither a
    hit nor a miss of the search; the scores are then a lower bound)."""
    unreadable: set[str] = set()

    def matches(evidence, hit):
        try:
            return evidence_matches(evidence, hit, content)
        except Unreadable:
            unreadable.add(evidence.key())
            return False
    return score_hits(case.evidence, call.hits, matches, locates), len(unreadable)


def run_variant(session: EvaluationSession, cases: Sequence[Case], top_k: int, variant: Variant,
                content: Content) -> dict[str, Any]:
    rows, channels, outcomes = [], Counter(), Counter()
    for case in cases:
        call = session.search(case.query, top_k, channels=variant.channels, rerank=variant.rerank)
        scored, unreadable = score_case(case, call, content)
        status, reason = execution(variant, call)
        for item in call.channels_used:
            channels[(item["channel"], item.get("embedding_contract"), item["outcome"])] += 1
        outcomes[call.outcome] += 1
        rows.append({"id": case.case_id, "group": case.group, "expected": len(case.evidence), **scored,
                     "latency_ms": round(call.elapsed_ms, 2), "outcome": call.outcome, "execution": status,
                     "execution_reason": reason, "unreadable": unreadable,
                     "returned": [{"rank": hit.get("rank"), "document_id": hit["element_ref"]["document_id"],
                                   "element_id": hit["element_ref"]["element_id"]} for hit in call.hits]})
    counts = Counter(row["execution"] for row in rows)
    if not counts[COMPLETED]:
        raise EvaluationError(f"{variant.name}: no case ran as the variant names (embedding model, vector index, "
                              "reranking model, policy)")
    session.check_snapshot()
    return {"name": variant.name, "channels": list(variant.channels), "rerank": variant.rerank,
            "outcomes": dict(sorted(outcomes.items())), "execution": {status: counts[status] for status in ORDER},
            "channel_outcomes": [{"channel": channel, "embedding_contract": contract, "outcome": outcome,
                                  "cases": count} for (channel, contract, outcome), count in sorted(
                                      channels.items(), key=lambda item: tuple(map(str, item[0])))],
            "unreadable_cases": [row["id"] for row in rows if row["unreadable"]],
            "overall": summarize(rows), "cases": rows}


def comparison(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The variants on the cases every one of them ran as requested and judged whole: a case any variant could not
    judge (`Unreadable`) is the evaluator's, not a difference between searches, and is left out."""
    ids = [row["id"] for row in results[0]["cases"]]
    rows = {result["name"]: {row["id"]: row for row in result["cases"]} for result in results}
    common = [case_id for case_id in ids
              if all(rows[name][case_id]["execution"] in COMPARABLE and not rows[name][case_id]["unreadable"]
                     for name in rows)]
    return {"case_count": len(common),
            "excluded": [{"id": case_id, "execution": {name: rows[name][case_id]["execution"] for name in rows},
                          "unreadable": {name: rows[name][case_id]["unreadable"] for name in rows}}
                         for case_id in ids if case_id not in common],
            "variants": {result["name"]: summarize([row for row in result["cases"] if row["id"] in common])
                         for result in results} if common else {}}


def evaluate(session: EvaluationSession, cases: Sequence[Case], top_k: int, choices: Sequence[Variant],
             content: Content, models: ModelUseLog | None = None) -> dict[str, Any]:
    if not cases:
        raise ValueError("provide at least one evaluation case")
    resolution = resolve_cases(session, cases)  # a case that does not fit its document stops it before any search
    cases = resolution.cases
    results = []
    for variant in choices:
        if models is not None:
            models.take()  # the models of this variant only
        result = run_variant(session, cases, top_k, variant, content)
        if models is not None:
            result["models_used"] = models.take()
        results.append(result)
    snapshot = session.snapshot
    return {"snapshot": {"snapshot_id": snapshot.snapshot_id, "captured_at": snapshot.captured_at.isoformat(),
                         "documents": dict(sorted(session.generations.items()))},
            "request_context": session.context.to_contract(),
            "embedding_spaces": [space.to_contract() for space in snapshot.embedding_spaces],
            "top_k": top_k, "case_count": len(cases), "cases_fingerprint": case_key(cases),
            "unresolved_cases": resolution.unresolved, "variants": results, "comparison": comparison(results)}
