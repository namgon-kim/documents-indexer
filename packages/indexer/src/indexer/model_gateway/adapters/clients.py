"""Provider HTTP clients the adapters wrap (moved from the PoC `dense_index.EmbeddingClient` and
`reranker.CohereReranker`; their request and response checks are unchanged). Inside a tool call the request
timeout is at most the call's remaining time (`indexer.deadline`); outside one it stays 90 seconds."""
import math
from dataclasses import dataclass

import httpx

from indexer.deadline import model_timeout
from indexer.embedding_input import byte_size, embedding_text


@dataclass(frozen=True)
class EmbeddingProfile:
    profile_id: str
    document_model: str
    query_model: str
    dimensions: int
    max_input_bytes: int | None = None  # the model's input limit; None: the provider decides
    batch_size: int = 24


class InvalidAnswer(ValueError):
    """The provider answered, but what it sent is not a valid result of the request."""


class UnreadableAnswer(InvalidAnswer):
    """The provider's answer could not be read at all (not JSON: a proxy's page, a broken response)."""


def read_answer(response: httpx.Response):
    try:
        return response.json()
    except ValueError as error:
        raise UnreadableAnswer("the provider's answer is not JSON") from error


class EmbeddingClient:
    """OpenAI-compatible `/embeddings`."""

    def __init__(self, client: httpx.Client, base_url: str, api_key: str, profile: EmbeddingProfile):
        self.client, self.base_url, self.api_key, self.profile = client, base_url.rstrip("/"), api_key, profile
        if (not profile.profile_id or not profile.document_model or not profile.query_model or profile.dimensions < 1
                or (profile.max_input_bytes is not None and profile.max_input_bytes < 256) or profile.batch_size < 1):
            raise ValueError("임베딩 프로필 설정을 확인해 주세요")

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        texts = [embedding_text(text) for text in texts]
        if not texts or any(not item.strip() for item in texts):
            raise ValueError("임베딩 입력이 비어 있습니다")
        if self.profile.max_input_bytes is not None and any(
                byte_size(text) > self.profile.max_input_bytes for text in texts):
            raise ValueError("질문이 임베딩 입력 바이트 제한을 넘었습니다. 질문을 줄여 주세요." if query
                             else "임베딩 입력 바이트 제한을 초과했습니다")
        if len(texts) > self.profile.batch_size:
            raise ValueError("임베딩 요청의 입력 수 제한을 초과했습니다")
        model = self.profile.query_model if query else self.profile.document_model
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        response = self.client.post(self.base_url + "/embeddings", headers=headers,
                                    json={"model": model, "input": texts}, timeout=model_timeout(90))
        response.raise_for_status()
        payload = read_answer(response)
        if (not isinstance(payload, dict) or payload.get("model") != model or not isinstance(payload.get("data"), list)
                or len(payload["data"]) != len(texts)):
            raise InvalidAnswer("임베딩 모델 또는 응답 개수가 일치하지 않습니다")
        vectors: list = [None] * len(texts)
        for item in payload["data"]:
            if not isinstance(item, dict):
                raise InvalidAnswer("임베딩 응답 형식이 올바르지 않습니다")
            index, vector = item.get("index"), item.get("embedding")
            if (type(index) is not int or not 0 <= index < len(texts) or vectors[index] is not None
                    or not isinstance(vector, list) or len(vector) != self.profile.dimensions
                    or not all(type(n) in (int, float) and math.isfinite(n) for n in vector) or not any(vector)):
                raise InvalidAnswer("임베딩 벡터가 유효하지 않습니다")
            vectors[index] = vector
        return vectors


class CohereReranker:
    """Cohere v2 `/rerank`: (candidate index, relevance score) best first."""

    def __init__(self, client: httpx.Client, base_url: str, api_key: str, model: str):
        self.client, self.base_url, self.api_key, self.model = client, base_url.rstrip("/"), api_key, model

    def rerank(self, query: str, documents: list[str], limit: int) -> list[tuple[int, float]]:
        if not documents:
            return []
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        response = self.client.post(self.base_url + "/rerank", headers=headers,
                                    json={"model": self.model, "query": query, "documents": documents,
                                          "top_n": min(limit, len(documents))}, timeout=model_timeout(90))
        response.raise_for_status()
        payload = read_answer(response)
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list) or len(results) > min(limit, len(documents)):
            raise InvalidAnswer("reranker 응답이 유효하지 않습니다")
        seen, ranked = set(), []
        for item in results:
            if not isinstance(item, dict):
                raise InvalidAnswer("reranker 응답 항목이 유효하지 않습니다")
            index, score = item.get("index"), item.get("relevance_score")
            if (type(index) is not int or not 0 <= index < len(documents) or index in seen
                    or type(score) not in (int, float) or not math.isfinite(score)):
                raise InvalidAnswer("reranker 응답 항목이 유효하지 않습니다")
            seen.add(index)
            ranked.append((index, float(score)))
        return ranked
