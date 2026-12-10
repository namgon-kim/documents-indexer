"""The variants of a retrieval evaluation over one session, and its report.

A variant is a choice the search tool offers (`SearchInput.channels`, `rerank`): lexical only, lexical + dense
(`hybrid`), each with reranking off or on. Every variant runs every case on the session's one read snapshot, so
variants and repeated runs differ only in the choice, never in the documents.

The numbers must mean what the variant says, so each case is judged by what its search really ran (`execution`):
a case in which the dense channel or the reranking did not run although there was something to apply it to
(a failed or skipped step: the result is the lexical or the unranked one) is listed under `fallback_cases` with its
reason and left out of the variant's numbers; a case with nothing to apply the step to (no candidate to rerank, no
document indexed in a dense space) counts, and is counted as `not_applicable`. A variant in which no case ran as it
names stops the evaluation. A case a search could not complete (`partial`: a document's check pending, a channel failed) is scored as the
requester was given it and is counted in the variant's `outcomes`.

The report keeps what two runs need to be compared — the snapshot's documents and their generations, the
requester's context, the embedding spaces, the models each variant really used and its channels — and no content:
no query, excerpt or cell text; only ids and ranks of what was provided.
"""
import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from indexer.evaluation.cases import Case
from indexer.evaluation.location import Content, evidence_matches, locates
from indexer.evaluation.metrics import score_hits, summarize
from indexer.evaluation.session import EvaluationError, EvaluationSession, ModelUseLog, SearchCall

LEXICAL, DENSE = "lexical", "dense"
DENSE_RAN = ("ok", "empty", "partial")  # a dense channel that searched (not `error`, not `not_applicable`)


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


def execution(variant: Variant, call: SearchCall) -> tuple[str, str | None]:
    """What this case's search really ran against what the variant names: `as_requested`; `not_applicable` (there
    was nothing the step could be applied to: no document indexed in a dense space, no candidate to rerank); or
    `fallback` with the reason (a step that failed or was skipped: the result is the lexical or the unranked one)."""
    status, reason = "as_requested", None
    if DENSE in variant.channels:
        dense = [item["outcome"] for item in call.channels_used if item["channel"] == DENSE]
        if any(outcome in DENSE_RAN for outcome in dense):
            pass
        elif dense and all(outcome == "not_applicable" for outcome in dense):
            status, reason = "not_applicable", "no document of the snapshot is indexed in a dense space"
        else:
            return "fallback", "the dense channel failed" if "error" in dense else "no dense space was searched"
    if variant.rerank and call.counts.get("reranked_count") is None:
        if not call.counts.get("retrieved_count"):
            status, reason = "not_applicable", "no candidate to rerank"
        else:
            return "fallback", "the reranking model failed" if call.rerank_failed else "reranking was skipped"
    return status, reason


def run_variant(session: EvaluationSession, cases: Sequence[Case], top_k: int, variant: Variant,
                content: Content) -> dict[str, Any]:
    rows, channels, outcomes = [], Counter(), Counter()
    for case in cases:
        call = session.search(case.query, top_k, channels=variant.channels, rerank=variant.rerank)
        scored = score_hits(case.evidence, call.hits, lambda evidence, hit: evidence_matches(evidence, hit, content),
                            lambda evidence, hit: locates(evidence, hit, content))
        status, reason = execution(variant, call)
        for item in call.channels_used:
            channels[(item["channel"], item.get("embedding_contract"), item["outcome"])] += 1
        outcomes[call.outcome] += 1
        rows.append({"id": case.case_id, "group": case.group, "expected": len(case.evidence), **scored,
                     "latency_ms": round(call.elapsed_ms, 2), "outcome": call.outcome, "execution": status,
                     "execution_reason": reason,
                     "returned": [{"rank": hit.get("rank"), "document_id": hit["element_ref"]["document_id"],
                                   "element_id": hit["element_ref"]["element_id"]} for hit in call.hits]})
    # A case in which the variant's step did not run is the lexical or unranked result, not the variant's: it is
    # listed, and left out of the variant's numbers.
    comparable = [row for row in rows if row["execution"] != "fallback"]
    if not comparable:
        raise EvaluationError(f"{variant.name}: no case ran as the variant names (embedding model, vector index, "
                              "reranking model, policy)")
    session.check_snapshot()
    return {"name": variant.name, "channels": list(variant.channels), "rerank": variant.rerank,
            "outcomes": dict(sorted(outcomes.items())), "scored_cases": len(comparable),
            "not_applicable_cases": sum(row["execution"] == "not_applicable" for row in comparable),
            "fallback_cases": [{"id": row["id"], "reason": row["execution_reason"]}
                               for row in rows if row["execution"] == "fallback"],
            "channel_outcomes": [{"channel": channel, "embedding_contract": contract, "outcome": outcome,
                                  "cases": count} for (channel, contract, outcome), count in sorted(
                                      channels.items(), key=lambda item: tuple(map(str, item[0])))],
            **summarize(comparable), "cases": rows}


def evaluate(session: EvaluationSession, cases: Sequence[Case], top_k: int, choices: Sequence[Variant],
             content: Content, models: ModelUseLog | None = None) -> dict[str, Any]:
    if not cases:
        raise ValueError("provide at least one evaluation case")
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
            "top_k": top_k, "case_count": len(cases), "cases_fingerprint": case_key(cases), "variants": results}
