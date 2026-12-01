"""Search engine candidate, rerank and result limits."""

from indexer.search_engine import SearchHit, SearchService


class _Retriever:
    def search(self, query, limit, document_id=None):
        return [SearchHit(f"chunk-{i:02d}", float(limit - i))
                for i in range(limit)]


class _Reranker:
    def __init__(self):
        self.calls = []

    def rerank(self, query, candidates, limit):
        self.calls.append((len(candidates), limit))
        return candidates[:limit]


def test_search_engine_50_10_can_return_ten_and_preserves_explicit_limit():
    reranker = _Reranker()
    engine = SearchService(_Retriever(), _Retriever(), reranker)
    counts = {}
    result = engine.search("기능", "hybrid", limit=20, rerank=True,
                           retrieval_top_n=50, rerank_top_n=10, counts=counts)
    assert len(result) == 10
    assert reranker.calls[-1] == (50, 10)
    assert counts["retrieval_top_n"] == 50
    assert counts["rerank_top_n"] == 10
    assert counts["result_limit"] == 10

    result = engine.search("기능", "hybrid", limit=5, rerank=True,
                           retrieval_top_n=50, rerank_top_n=10)
    assert len(result) == 5
    assert reranker.calls[-1] == (50, 10)
