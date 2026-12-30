"""Search worlds: ingestion over memory or PostgreSQL stores with the real model gateway, a fake embedding
provider (deterministic bag-of-words vectors over a mock HTTP transport) and Qdrant (local mode, or a server
when INDEXER_TEST_QDRANT_URL is set). No real provider is reached."""
import hashlib
import json
import re

from indexer.contract.model_refs import TaskType
from indexer.contract.search import SearchRequest
from indexer.ingestion.assembly import memory_stores, postgres_stores
from indexer.search.vector_index import QdrantVectorIndex

from tests.support.faults import FakeClock
from tests.support.ingestion import ADMIN, _world, context
from tests.support.models import make_world, model, provider, put_task_default
from tests.support.qdrant import qdrant_space
from tests.support.stores import postgres_database

DIMENSIONS = {"doc-a": 16, "q-a": 16, "doc-b": 8, "q-b": 8}


def fake_vector(text: str, dimension: int) -> list[float]:
    vector = [0.0] * dimension
    for token in re.findall(r"[^\W_]+", text.lower()):
        vector[int(hashlib.sha256(token.encode()).hexdigest()[:8], 16) % dimension] += 1.0
    vector[-1] += 0.01
    return vector


class FakeEmbeddings:
    """`/embeddings` of every fake provider; `failing` hosts answer 500 (a space outage)."""

    def __init__(self):
        self.failing: set[str] = set()
        self.calls: list[tuple[str, int]] = []  # (model, input count)
        self.max_bytes: int | None = None  # the provider's own input limit (not registered): 400 above it
        self.rejected = 0

    def __call__(self, request):
        data = json.loads(request.content)
        if request.url.host in self.failing:
            return 500, {"error": "down"}
        if self.max_bytes is not None and any(len(text.encode()) > self.max_bytes for text in data["input"]):
            self.rejected += 1
            return 400, {"error": {"message": "This model's maximum context length is exceeded: input is too long"}}
        self.calls.append((data["model"], len(data["input"])))
        return 200, {"model": data["model"], "data": [
            {"index": index, "embedding": fake_vector(text, DIMENSIONS[data["model"]])}
            for index, text in enumerate(data["input"])]}


class FakeReranker:
    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, request):
        data = json.loads(request.content)
        self.calls.append(data["documents"])
        order = list(reversed(range(len(data["documents"]))))[:data["top_n"]]
        return 200, {"results": [{"index": index, "relevance_score": 1.0 - rank / 10}
                                 for rank, index in enumerate(order)]}


def register_embeddings(models, *, reranker: bool = False) -> None:
    models.service.put_provider(provider("loc-a", data_location="local"), credential=None)
    models.service.put_provider(provider("loc-b", data_location="local"), credential=None)
    models.service.put_model(model("emb-a", "loc-a", "embedding", settings={
        "document_model": "doc-a", "query_model": "q-a", "dimension_count": 16, "batch_size": 4}))
    models.service.put_model(model("emb-b", "loc-b", "embedding", settings={
        "document_model": "doc-b", "query_model": "q-b", "dimension_count": 8}))
    put_task_default(models.service, TaskType.EMBEDDING, "emb-a", [], ADMIN, None)
    if reranker:
        models.service.put_provider(provider("rr", provider_kind="cohere", data_location="local"),
                                    credential="sk-test-rerank")
        models.service.put_model(model("rerank-1", "rr", "reranker"))
        put_task_default(models.service, TaskType.RERANKING, "rerank-1", [], ADMIN, None)


def search_world(request, backend: str, *, reranker: bool = False):
    clock, tmp_path = FakeClock(), request.getfixturevalue("tmp_path")
    models = make_world(tmp_path)
    embeddings, rerank = FakeEmbeddings(), FakeReranker()
    models.http.handlers["/embeddings"] = embeddings
    models.http.handlers["/rerank"] = rerank
    register_embeddings(models, reranker=reranker)
    client, prefix = qdrant_space(request)
    vectors = QdrantVectorIndex(client, prefix=prefix)
    if backend == "memory":
        stores = memory_stores(tmp_path / "objects", clock=clock.now, vectors=vectors)
    else:
        stores = postgres_stores(postgres_database(request), tmp_path / "objects", clock=clock.now,
                                 vectors=vectors)
    world = _world(stores, clock, models=models)
    world.embeddings, world.rerank = embeddings, rerank
    return world


def ranked(snapshot, query: str, actor=None, **fields) -> SearchRequest:
    return SearchRequest.model_validate({
        "snapshot_id": snapshot.snapshot_id, "request_context": context(actor).to_contract() if actor else
        context().to_contract(), "mode": "ranked", "query": query, "limit": fields.pop("limit", 10), **fields})


def exact(snapshot, values, actor=None, **fields) -> SearchRequest:
    condition = {"target": fields.pop("target", "identifier"), "values": list(values),
                 "normalization": fields.pop("normalization", ["unicode_nfc", "case_fold", "width_fold"]),
                 "match": fields.pop("match", "exact")}
    return SearchRequest.model_validate({
        "snapshot_id": snapshot.snapshot_id, "request_context": context(actor).to_contract() if actor else
        context().to_contract(), "mode": "exact_match", "exact_conditions": [condition],
        "limit": fields.pop("limit", 20), **fields})
