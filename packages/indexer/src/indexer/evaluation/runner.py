"""The variants of a retrieval evaluation over one session, and its report.

A variant is a choice the search tool offers (`SearchInput.channels`, `rerank`): lexical only, lexical + dense
(`hybrid`), each with reranking off or on. Every variant runs every case on the session's one read snapshot, so
variants and repeated runs differ only in the choice, never in the documents.

The numbers must mean what the variant says, so a variant that did not run what it names stops the evaluation:
a dense variant in which no case searched a dense space (no embedding model, no vector index, nothing indexed),
a reranking variant in which no case with candidates was reranked (no model fits the policy, or it failed).
A case a search could not complete (`partial`: a document's check pending, a channel failed) is scored as the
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
from indexer.evaluation.location import CellReader, evidence_matches
from indexer.evaluation.metrics import score_hits, summarize
from indexer.evaluation.session import EvaluationError, EvaluationSession, ModelUseLog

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


def run_variant(session: EvaluationSession, cases: Sequence[Case], top_k: int, variant: Variant,
                cells: CellReader) -> dict[str, Any]:
    rows, channels, outcomes = [], Counter(), Counter()
    searched_dense = reranked_cases = with_candidates = 0
    for case in cases:
        call = session.search(case.query, top_k, channels=variant.channels, rerank=variant.rerank)
        scored = score_hits(case.evidence, call.hits, lambda evidence, hit: evidence_matches(evidence, hit, cells))
        reranked = call.counts.get("reranked_count") is not None
        reranked_cases += reranked
        with_candidates += bool(call.counts.get("retrieved_count"))
        used = {(item["channel"], item.get("embedding_contract")) for item in call.channels_used
                if item["outcome"] != "not_applicable"}
        for item in call.channels_used:
            channels[(item["channel"], item.get("embedding_contract"), item["outcome"])] += 1
        searched_dense += any(item["channel"] == DENSE and item["outcome"] in DENSE_RAN for item in call.channels_used)
        outcomes[call.outcome] += 1
        rows.append({"id": case.case_id, "group": case.group, "expected": len(case.evidence), **scored,
                     "latency_ms": round(call.elapsed_ms, 2), "outcome": call.outcome, "reranked": reranked,
                     "searched": sorted(f"{channel}:{contract}" if contract else channel
                                        for channel, contract in used),
                     "returned": [{"rank": hit.get("rank"), "document_id": hit["element_ref"]["document_id"],
                                   "element_id": hit["element_ref"]["element_id"]} for hit in call.hits]})
    if DENSE in variant.channels and not searched_dense:
        raise EvaluationError(f"{variant.name}: no case searched a dense space (embedding model, vector index)")
    if variant.rerank and with_candidates and not reranked_cases:
        raise EvaluationError(f"{variant.name}: no case was reranked (reranking model, policy)")
    session.check_snapshot()
    return {"name": variant.name, "channels": list(variant.channels), "rerank": variant.rerank,
            "outcomes": dict(sorted(outcomes.items())), "reranked_cases": reranked_cases,
            "channel_outcomes": [{"channel": channel, "embedding_contract": contract, "outcome": outcome,
                                  "cases": count} for (channel, contract, outcome), count in sorted(
                                      channels.items(), key=lambda item: tuple(map(str, item[0])))],
            **summarize(rows), "cases": rows}


def evaluate(session: EvaluationSession, cases: Sequence[Case], top_k: int, choices: Sequence[Variant],
             cells: CellReader, models: ModelUseLog | None = None) -> dict[str, Any]:
    if not cases:
        raise ValueError("provide at least one evaluation case")
    results = []
    for variant in choices:
        if models is not None:
            models.take()  # the models of this variant only
        result = run_variant(session, cases, top_k, variant, cells)
        if models is not None:
            result["models_used"] = models.take()
        results.append(result)
    snapshot = session.snapshot
    return {"snapshot": {"snapshot_id": snapshot.snapshot_id, "captured_at": snapshot.captured_at.isoformat(),
                         "documents": dict(sorted(session.generations.items()))},
            "request_context": session.context.to_contract(),
            "embedding_spaces": [space.to_contract() for space in snapshot.embedding_spaces],
            "top_k": top_k, "case_count": len(cases), "cases_fingerprint": case_key(cases), "variants": results}
