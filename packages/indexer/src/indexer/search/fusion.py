"""Rank fusion and ranked-search limits (contract 5.5; ported from the PoC `search_engine`)."""
from collections.abc import Hashable, Sequence

MAX_RETRIEVAL_TOP_N = 100
MAX_RESULT_LIMIT = 20
DEFAULT_RETRIEVAL_TOP_N = 25
DEFAULT_RERANK_TOP_N = 5
# A search scoped to one XLSX document keeps the wider PoC limits (`_ranking_for_document`).
XLSX_RETRIEVAL_TOP_N = 50
XLSX_RERANK_TOP_N = 10
RRF_K = 60


def reciprocal_rank_fusion[K: Hashable](rankings: Sequence[Sequence[K]], limit: int, k: int = RRF_K
                                        ) -> list[tuple[K, float]]:
    """Combine rankings by rank only (scores of different channels or spaces are never compared, 5.5)."""
    if limit < 1 or k < 1:
        raise ValueError("limit and k must be positive")
    scores: dict[K, float] = {}
    for ranking in rankings:
        seen = set()
        for rank, key in enumerate(ranking, 1):
            if key in seen:
                continue
            seen.add(key)
            scores[key] = scores.get(key, 0) + 1 / (k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], str(item[0])))[:limit]
