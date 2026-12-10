"""The retrieval metrics (the definitions of the former `scripts/evaluate.py`).

Per case, over the hits in rank order: `hit` (some expected evidence is among them), `recall` (the share of the
case's expected evidence that is), `reciprocal_rank` (1 over the rank of the first hit that is expected evidence,
0 when none). Over cases: their means, the nearest-rank p50 and p95 of the response times, and the same means per
`group`.
"""
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from indexer.evaluation.cases import Evidence


def score_hits(expected: Sequence[Evidence], hits: Sequence[Mapping[str, Any]],
               matches: Callable[[Evidence, Mapping[str, Any]], bool]) -> dict[str, Any]:
    found: set[int] = set()
    first_rank = None
    for rank, hit in enumerate(hits, 1):
        overlap = {index for index, evidence in enumerate(expected) if matches(evidence, hit)}
        if overlap and first_rank is None:
            first_rank = rank
        found |= overlap
    return {"hit": first_rank is not None, "recall": len(found) / len(expected),
            "reciprocal_rank": 1 / first_rank if first_rank else 0, "first_rank": first_rank}


def percentile(values: Sequence[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[math.ceil(share * len(ordered)) - 1]


def _means(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {"count": len(rows), "hit_rate": sum(row["hit"] for row in rows) / len(rows),
            "recall": sum(row["recall"] for row in rows) / len(rows),
            "mrr": sum(row["reciprocal_rank"] for row in rows) / len(rows)}


def summarize(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregates of case rows (`score_hits` plus `group` and `latency_ms`)."""
    if not rows:
        raise ValueError("provide at least one evaluation case")
    latency = [row["latency_ms"] for row in rows]
    return {**_means(rows), "p50_ms": percentile(latency, 0.5), "p95_ms": percentile(latency, 0.95),
            "by_group": {group: _means([row for row in rows if row["group"] == group])
                         for group in sorted({row["group"] for row in rows})}}
