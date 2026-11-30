import json

import httpx
from indexer.model_gateway.adapters.clients import CohereReranker, EmbeddingClient, EmbeddingProfile


def test_cohere_rerank_maps_indices_to_original_chunks():
    def handler(request):
        data = json.loads(request.content)
        assert data["documents"] == ["문서 A", "문서 B"]
        return httpx.Response(200, json={"results": [{"index": 1, "relevance_score": 0.9}]})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        reranker = CohereReranker(http, "https://example.test/v2", "key", "model")
        assert reranker.rerank("질문", ["문서 A", "문서 B"], 1) == [(1, 0.9)]


def test_embedding_rejects_wrong_model_dimension_and_invalid_numbers():
    import pytest

    responses = [
        {"model": "other", "data": [{"index": 0, "embedding": [1.0, 0.5]}]},
        {"model": "doc", "data": [{"index": 0, "embedding": [1.0]}]},
        {"model": "doc", "data": [{"index": 0, "embedding": [0.0, 0.0]}]},
        {"model": "doc", "data": [{"index": 1, "embedding": [1.0, 0.5]}]},
    ]
    for payload in responses:
        with httpx.Client(transport=httpx.MockTransport(lambda _, result=payload: httpx.Response(200, json=result))) as http:
            embedder = EmbeddingClient(http, "https://example.test/v1", "key", EmbeddingProfile("p", "doc", "query", 2))
            with pytest.raises(ValueError):
                embedder.embed(["본문"])
