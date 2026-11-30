"""Vector index over Qdrant (plan P-11 decision: one collection per embedding space; plan P-08 decision:
candidate A, publication membership marks).

- A space (`embedding_contract`) has its own collection `<prefix><hex of the contract>`; a new space never
  rewrites existing points, a document not indexed in a space is simply absent from it, and spaces never mix.
- One point per representation (id = UUID5 of the representation id). Its payload holds the immutable
  representation attributes, the `embedding_input_hash` (vector reuse) and `publication_ids`: the publications
  the point belongs to. A point written for a publication that never commits is invisible, because searches
  only match the committed publications of the snapshot (non-visible preparation, late writes harmless).
- Searches filter by `publication_ids` ∈ the call's scope (and, for conditions the payload lacks, the exact
  representation ids) inside the Qdrant query: the access prefilter is applied before candidates exist.
Document access attributes are not copied into payloads (see `search.service`).
"""
import threading
import uuid
import warnings
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from indexer.search.scope import Scope
from qdrant_client import QdrantClient, models

_NAMESPACE = uuid.UUID("6f1c3c2e-6c0b-4b5e-9a57-2f7e2d6d1a10")
_BATCH = 256


def point_id(representation_id: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, representation_id))


@dataclass(frozen=True)
class VectorPoint:
    representation_id: str
    document_id: str
    vector: list[float]
    embedding_input_hash: str
    kind: str
    element_type: str
    page_numbers: list[int] | None
    excluded_from_fact_search: bool


class QdrantVectorIndex:
    def __init__(self, client: QdrantClient, *, prefix: str = "rep_"):
        self._client, self._prefix = client, prefix
        self._lock = threading.RLock()  # local mode is not safe for concurrent writers

    def collection(self, embedding_contract: str) -> str:
        return self._prefix + embedding_contract.removeprefix("sha256:")[:40]

    def _collections(self) -> list[str]:
        return [item.name for item in self._client.get_collections().collections if item.name.startswith(self._prefix)]

    def ensure_space(self, embedding_contract: str, dimension: int) -> None:
        name = self.collection(embedding_contract)
        with self._lock:
            if self._client.collection_exists(name):
                size = self._client.get_collection(name).config.params.vectors.size
                if size != dimension:
                    raise ValueError("the embedding space's dimension changed")
                return
            self._client.create_collection(name, vectors_config=models.VectorParams(
                size=dimension, distance=models.Distance.COSINE))
            with warnings.catch_warnings():  # local mode ignores payload indexes
                warnings.simplefilter("ignore", UserWarning)
                self._index_fields(name)

    def _index_fields(self, name: str) -> None:
        for field, schema in (("publication_ids", models.PayloadSchemaType.KEYWORD),
                              ("document_id", models.PayloadSchemaType.KEYWORD),
                              ("embedding_input_hash", models.PayloadSchemaType.KEYWORD),
                              ("page_numbers", models.PayloadSchemaType.INTEGER)):
            self._client.create_payload_index(name, field, schema)

    def find_vectors(self, embedding_contract: str, input_hashes: Collection[str]) -> dict[str, list[float]]:
        """Stored vectors of the same input in this space (5.1 reuse by `embedding_input_hash`)."""
        name = self.collection(embedding_contract)
        found: dict[str, list[float]] = {}
        hashes = list(set(input_hashes))
        with self._lock:
            if not hashes or not self._client.collection_exists(name):
                return found
            for start in range(0, len(hashes), _BATCH):
                points, _ = self._client.scroll(name, scroll_filter=models.Filter(must=[models.FieldCondition(
                    key="embedding_input_hash", match=models.MatchAny(any=hashes[start:start + _BATCH]))]),
                    limit=10_000, with_vectors=True, with_payload=["embedding_input_hash"])
                for point in points:
                    found.setdefault(point.payload["embedding_input_hash"], list(point.vector))
        return found

    def existing(self, embedding_contract: str, representation_ids: Collection[str]) -> dict[str, list[str]]:
        """representation id → publication ids, for the points already stored."""
        name = self.collection(embedding_contract)
        ids = list(set(representation_ids))
        result: dict[str, list[str]] = {}
        with self._lock:
            if not ids or not self._client.collection_exists(name):
                return result
            for start in range(0, len(ids), _BATCH):
                for point in self._client.retrieve(name, [point_id(key) for key in ids[start:start + _BATCH]],
                                                   with_payload=["representation_id", "publication_ids"]):
                    result[point.payload["representation_id"]] = list(point.payload.get("publication_ids") or [])
        return result

    def upsert(self, embedding_contract: str, publication_id: str, points: Sequence[VectorPoint],
               members: Collection[str]) -> None:
        """Write new points with this publication, and add the publication to existing member points
        (`members`: representation ids whose point exists and is reused). Idempotent."""
        name = self.collection(embedding_contract)
        with self._lock:
            current = self.existing(embedding_contract, [*members, *(point.representation_id for point in points)])
            new = [point for point in points if point.representation_id not in current]
            for start in range(0, len(new), _BATCH):
                self._client.upsert(name, [models.PointStruct(
                    id=point_id(point.representation_id), vector=point.vector,
                    payload={"representation_id": point.representation_id, "document_id": point.document_id,
                             "embedding_input_hash": point.embedding_input_hash, "kind": point.kind,
                             "element_type": point.element_type, "page_numbers": point.page_numbers or [],
                             "excluded_from_fact_search": point.excluded_from_fact_search,
                             "publication_ids": [publication_id]}) for point in new[start:start + _BATCH]],
                    wait=True)
            for key, publications in current.items():
                if publication_id not in publications:
                    self._client.set_payload(name, {"publication_ids": sorted({*publications, publication_id})},
                                             points=[point_id(key)], wait=True)

    def count(self, embedding_contract: str, publication_id: str) -> int:
        name = self.collection(embedding_contract)
        with self._lock:
            if not self._client.collection_exists(name):
                return 0
            return self._client.count(name, count_filter=models.Filter(must=[models.FieldCondition(
                key="publication_ids", match=models.MatchValue(value=publication_id))]), exact=True).count

    def search(self, embedding_contract: str, vector: list[float], scope: Scope, limit: int,
               representation_ids: Collection[str] | None = None) -> list[tuple[str, float]]:
        name = self.collection(embedding_contract)
        if not scope.publication_ids or (representation_ids is not None and not representation_ids):
            return []
        must: list = [models.FieldCondition(key="publication_ids",
                                            match=models.MatchAny(any=list(scope.publication_ids)))]
        if not scope.include_excluded:
            must.append(models.FieldCondition(key="excluded_from_fact_search", match=models.MatchValue(value=False)))
        if scope.kinds is not None:
            must.append(models.FieldCondition(key="kind", match=models.MatchAny(any=list(scope.kinds))))
        if scope.element_types is not None:
            must.append(models.FieldCondition(key="element_type", match=models.MatchAny(any=list(scope.element_types))))
        if scope.page_range is not None:
            must.append(models.FieldCondition(key="page_numbers", range=models.Range(
                gte=scope.page_range[0], lte=scope.page_range[1])))
        if representation_ids is not None:
            must.append(models.HasIdCondition(has_id=[point_id(key) for key in representation_ids]))
        with self._lock:
            if not self._client.collection_exists(name):
                return []
            response = self._client.query_points(name, query=vector, query_filter=models.Filter(must=must),
                                                 limit=limit, with_payload=["representation_id"])
        return [(point.payload["representation_id"], point.score) for point in response.points]

    def remove_publication(self, publication_id: str) -> None:
        """Retention: drop the publication from every point; points left without publications are deleted."""
        with self._lock:
            for name in self._collections():
                found, offset = [], None
                while True:
                    points, offset = self._client.scroll(name, scroll_filter=models.Filter(must=[
                        models.FieldCondition(key="publication_ids", match=models.MatchValue(value=publication_id))]),
                        limit=_BATCH, offset=offset, with_payload=["publication_ids"])
                    found += points
                    if offset is None:
                        break
                for point in found:
                    rest = [item for item in point.payload["publication_ids"] if item != publication_id]
                    if rest:
                        self._client.set_payload(name, {"publication_ids": rest}, points=[point.id], wait=True)
                    else:
                        self._client.delete(name, models.PointIdsList(points=[point.id]), wait=True)

    def remove(self, representation_ids: Collection[str]) -> None:
        ids = [point_id(key) for key in representation_ids]
        if not ids:
            return
        with self._lock:
            for name in self._collections():
                self._client.delete(name, models.PointIdsList(points=ids), wait=True)

    def remove_document(self, document_id: str) -> None:
        with self._lock:
            for name in self._collections():
                self._client.delete(name, models.FilterSelector(filter=models.Filter(must=[models.FieldCondition(
                    key="document_id", match=models.MatchValue(value=document_id))])), wait=True)
