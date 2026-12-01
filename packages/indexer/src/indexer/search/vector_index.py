"""Vector index over Qdrant (plan P-11 decision: one collection per embedding space; plan P-08 decision:
candidate A, publication membership marks).

- A space (`embedding_contract`) has its own collection `<prefix><hex of the contract>`; a new space never
  rewrites existing points, a document not indexed in a space is simply absent from it, and spaces never mix.
- One point per embedding part of a representation (`search.embedding`: one part when the space's model takes
  the representation whole; id = UUID5 of the representation id and part index). Its payload holds the
  immutable representation attributes, the part's index, count and character range, the part's
  `embedding_input_hash` (vector reuse) and `publication_ids`: the publications the point belongs to. A
  representation is in the space only when all its parts are (`existing`, `count`).
- A search returns each representation once, by its best part (Qdrant grouping by `representation_id`): the
  parts of one representation are merged in the space before the channels are fused (5.5). A point written for a publication that never commits is invisible, because searches
  only match the committed publications of the snapshot (non-visible preparation, late writes harmless).
- Searches filter by `publication_ids` ∈ the call's scope (and, for conditions the payload lacks, the exact
  representation ids) inside the Qdrant query: the access prefilter is applied before candidates exist.
- `publication_ids` is changed by read-modify-write (Qdrant has no atomic array add/remove), so every change of a
  space's memberships (new publication, late write of an earlier worker, retention cleanup) runs under that
  space's membership lock. In one process the lock is shared by every index object on the same client; across
  worker processes the store set installs a PostgreSQL advisory lock (`postgres_membership_lock`).
- A space whose collection is missing is an error, not an empty result (`SpaceMissing`): the caller decides from
  the publications' channel states whether the space should exist (5.5).
Document access attributes are not copied into payloads (see `search.service`).
"""
import threading
import uuid
import warnings
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field

from indexer.deadline import DeadlineExceeded, expired, whole_seconds
from indexer.search.scope import Scope
from qdrant_client import QdrantClient, models

_NAMESPACE = uuid.UUID("6f1c3c2e-6c0b-4b5e-9a57-2f7e2d6d1a10")
_BATCH = 256


MembershipLock = Callable[[str], AbstractContextManager]
_LOCAL_LOCKS: dict[tuple[int, str], threading.RLock] = {}
_LOCAL_GUARD = threading.Lock()


def local_membership_lock(client: QdrantClient) -> MembershipLock:
    """One lock per (client, collection) in this process, shared by every index object on that client."""
    @contextmanager
    def lock(name: str) -> Iterator[None]:
        with _LOCAL_GUARD:
            held = _LOCAL_LOCKS.setdefault((id(client), name), threading.RLock())
        with held:
            yield
    return lock


def postgres_membership_lock(db) -> MembershipLock:
    """A PostgreSQL advisory lock per collection on a connection of its own (`Database.advisory_lock`): it
    serializes membership changes of every worker process and joins no caller transaction, so it is never part
    of a row-lock cycle."""
    def lock(name: str) -> AbstractContextManager:
        return db.advisory_lock(f"vector-membership:{name}")
    return lock


class SpaceMissing(Exception):
    """The space's collection does not exist."""


def _bounded[T](request: Callable[..., T], *args, **kwargs) -> T:
    """A Qdrant read under the tool call's deadline (`indexer.deadline`): the request timeout is the time left, in
    Qdrant's whole seconds; a failure once the deadline passed is `DEADLINE_EXCEEDED`. Outside a call: unchanged."""
    seconds = whole_seconds()
    if seconds is None:
        return request(*args, **kwargs)
    try:
        return request(*args, timeout=seconds, **kwargs)
    except Exception as error:
        if expired():
            raise DeadlineExceeded() from error
        raise


def point_id(representation_id: str, part: int = 0) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{representation_id}#{part}"))


@dataclass(frozen=True)
class VectorPoint:
    representation_id: str
    document_id: str
    vector: list[float]
    embedding_input_hash: str  # of this part's input
    kind: str
    element_type: str
    page_numbers: list[int] | None
    excluded_from_fact_search: bool
    part_index: int = 0
    part_count: int = 1
    char_start: int = 0  # the part's range in the representation's NFC text
    char_end: int = 0


@dataclass(frozen=True)
class StoredPart:
    point_id: str
    input_hash: str
    start: int
    end: int


@dataclass
class StoredRepresentation:
    """The points of one representation in a space."""
    part_count: int
    points: dict[int, str]  # part index → point id
    publications: set[str]
    parts: dict[int, StoredPart] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return set(self.points) == set(range(self.part_count))

    def matches(self, plan: Sequence[tuple[str, int, int]]) -> bool:
        """All parts of the split plan stored, each with the plan's input hash and range — and nothing else."""
        return self.part_count == len(plan) and set(self.parts) == set(range(len(plan))) and all(
            (self.parts[index].input_hash, self.parts[index].start, self.parts[index].end) == expected
            for index, expected in enumerate(plan))


class QdrantVectorIndex:
    def __init__(self, client: QdrantClient, *, prefix: str = "rep_", membership_lock: MembershipLock | None = None):
        self._client, self._prefix = client, prefix
        self._lock = threading.RLock()  # local mode is not safe for concurrent writers
        self._local = local_membership_lock(client)
        self._membership = membership_lock or self._local

    def use_membership_lock(self, lock: MembershipLock) -> None:
        """Install the cross-process membership lock (the store set does, with its database)."""
        self._membership = lock

    @contextmanager
    def _changing(self, name: str) -> Iterator[None]:
        """Membership changes of one collection: the in-process lock first (waiters of this process hold no
        database connection), then the cross-process lock."""
        with self._local(name), self._membership(name), self._lock:
            yield

    def collection(self, embedding_contract: str) -> str:
        return self._prefix + embedding_contract.removeprefix("sha256:")[:40]

    def _collections(self) -> list[str]:
        return [item.name for item in self._client.get_collections().collections if item.name.startswith(self._prefix)]

    def ensure_space(self, embedding_contract: str, dimension: int) -> None:
        """Create the space's collection once, under the membership lock (workers of other processes too). A
        collection another writer created meanwhile is reused after checking its dimension; its payload indexes
        are (re)declared, which is idempotent."""
        name = self.collection(embedding_contract)
        with self._changing(name):
            if not self._client.collection_exists(name):
                try:
                    self._client.create_collection(name, vectors_config=models.VectorParams(
                        size=dimension, distance=models.Distance.COSINE))
                except Exception:
                    if not self._client.collection_exists(name):
                        raise  # a real failure, not a concurrent creation
            size = self._client.get_collection(name).config.params.vectors.size
            if size != dimension:
                raise ValueError("the embedding space's dimension changed")
            with warnings.catch_warnings():  # local mode ignores payload indexes
                warnings.simplefilter("ignore", UserWarning)
                self._index_fields(name)

    def _index_fields(self, name: str) -> None:
        for key, schema in (("publication_ids", models.PayloadSchemaType.KEYWORD),
                              ("representation_id", models.PayloadSchemaType.KEYWORD),
                              ("document_id", models.PayloadSchemaType.KEYWORD),
                              ("embedding_input_hash", models.PayloadSchemaType.KEYWORD),
                              ("page_numbers", models.PayloadSchemaType.INTEGER)):
            self._client.create_payload_index(name, key, schema)

    def find_vectors(self, embedding_contract: str, input_hashes: Collection[str]) -> dict[str, list[float]]:
        """Stored vectors of the same input in this space (5.1 reuse by `embedding_input_hash`)."""
        name = self.collection(embedding_contract)
        found: dict[str, list[float]] = {}
        hashes = list(set(input_hashes))
        with self._lock:
            if not hashes or not self._client.collection_exists(name):
                return found
            for start in range(0, len(hashes), _BATCH):
                points, _ = _bounded(self._client.scroll, name, scroll_filter=models.Filter(must=[
                    models.FieldCondition(key="embedding_input_hash",
                                          match=models.MatchAny(any=hashes[start:start + _BATCH]))]),
                    limit=10_000, with_vectors=True, with_payload=["embedding_input_hash"])
                for point in points:
                    found.setdefault(point.payload["embedding_input_hash"], list(point.vector))
        return found

    def _scroll(self, name: str, condition) -> list:
        found, offset = [], None
        while True:
            points, offset = _bounded(
                self._client.scroll, name, scroll_filter=models.Filter(must=[condition]), limit=_BATCH, offset=offset,
                with_payload=["representation_id", "part_index", "part_count", "publication_ids",
                              "embedding_input_hash", "char_start", "char_end"])
            found += points
            if offset is None:
                return found

    def stored(self, embedding_contract: str, representation_ids: Collection[str]
               ) -> dict[str, StoredRepresentation]:
        """The points already stored for these representations (complete or not)."""
        name = self.collection(embedding_contract)
        ids = list(set(representation_ids))
        result: dict[str, StoredRepresentation] = {}
        with self._lock:
            if not ids or not self._client.collection_exists(name):
                return result
            for start in range(0, len(ids), _BATCH):
                for point in self._scroll(name, models.FieldCondition(
                        key="representation_id", match=models.MatchAny(any=ids[start:start + _BATCH]))):
                    payload = point.payload
                    entry = result.setdefault(payload["representation_id"], StoredRepresentation(
                        int(payload.get("part_count", 1)), {}, set(payload.get("publication_ids") or [])))
                    index = int(payload.get("part_index", 0))
                    entry.points[index] = point.id
                    entry.parts[index] = StoredPart(point.id, payload.get("embedding_input_hash", ""),
                                                    int(payload.get("char_start", 0)), int(payload.get("char_end", 0)))
                    entry.part_count = int(payload.get("part_count", 1))
                    entry.publications &= set(payload.get("publication_ids") or [])
        return result

    def existing(self, embedding_contract: str, representation_ids: Collection[str]) -> dict[str, list[str]]:
        """representation id → publication ids, for the representations stored with all their parts."""
        return {key: sorted(entry.publications)
                for key, entry in self.stored(embedding_contract, representation_ids).items() if entry.complete}

    def upsert(self, embedding_contract: str, publication_id: str, points: Sequence[VectorPoint],
               members: Collection[str], *, accepts: Callable[[], bool] | None = None,
               memberships: Callable[[Collection[str]], dict[str, set[str]]] | None = None) -> bool:
        """Write the new points with this publication, and add the publication to every point of the existing
        member representations (`members`: stored complete and reused). Idempotent.

        `accepts` is checked under the membership lock right before writing: a late writer whose publication was
        aborted or retired meanwhile (and released, `remove` under the same lock) writes nothing. Returns
        whether it wrote. A point written again (a part of another split plan replaced) keeps the publications
        it belongs to: `memberships` gives the authoritative unreleased ones (`PublicationStore.member_publications`),
        released ones are not restored."""
        name = self.collection(embedding_contract)
        with self._changing(name):
            if accepts is not None and not accepts():
                return False
            keys = {*members, *(point.representation_id for point in points)}
            current = self.stored(embedding_contract, keys)
            # A stored part is kept only when it is the plan's part (same input hash and range); a part of another
            # split (an interrupted earlier attempt) is overwritten, and parts beyond the plan are deleted.
            new = []
            for point in points:
                stored = current.get(point.representation_id)
                part = stored.parts.get(point.part_index) if stored else None
                if part is None or (part.input_hash, part.start, part.end) != (
                        point.embedding_input_hash, point.char_start, point.char_end) or (
                        stored.part_count != point.part_count):
                    new.append(point)
            counts = {point.representation_id: point.part_count for point in points}
            extra = [part.point_id for key, count in counts.items() if key in current
                     for index, part in current[key].parts.items() if index >= count]
            if extra:
                self._client.delete(name, models.PointIdsList(points=extra), wait=True)
            owners = memberships([point.representation_id for point in new]) if memberships and new else {}
            for start in range(0, len(new), _BATCH):
                self._client.upsert(name, [models.PointStruct(
                    id=point_id(point.representation_id, point.part_index), vector=point.vector,
                    payload={"representation_id": point.representation_id, "document_id": point.document_id,
                             "embedding_input_hash": point.embedding_input_hash, "kind": point.kind,
                             "element_type": point.element_type, "page_numbers": point.page_numbers or [],
                             "excluded_from_fact_search": point.excluded_from_fact_search,
                             "part_index": point.part_index, "part_count": point.part_count,
                             "char_start": point.char_start, "char_end": point.char_end,
                             "publication_ids": sorted({publication_id,
                                                        *owners.get(point.representation_id, ())})})
                    for point in new[start:start + _BATCH]],
                    wait=True)
            for start in range(0, len(keys), _BATCH):
                batch = sorted(keys)[start:start + _BATCH]
                for point in self._scroll(name, models.FieldCondition(key="representation_id",
                                                                       match=models.MatchAny(any=batch))):
                    publications = point.payload.get("publication_ids") or []
                    if publication_id not in publications:
                        self._client.set_payload(name, {"publication_ids": sorted({*publications, publication_id})},
                                                 points=[point.id], wait=True)
        return True

    def count(self, embedding_contract: str, publication_id: str) -> int:
        """The publication's representations stored in the space with all their parts."""
        name = self.collection(embedding_contract)
        with self._lock:
            if not self._client.collection_exists(name):
                return 0
            parts: dict[str, set[int]] = {}
            totals: dict[str, int] = {}
            for point in self._scroll(name, models.FieldCondition(key="publication_ids",
                                                                  match=models.MatchValue(value=publication_id))):
                key = point.payload["representation_id"]
                parts.setdefault(key, set()).add(int(point.payload.get("part_index", 0)))
                totals[key] = int(point.payload.get("part_count", 1))
            return sum(1 for key, found in parts.items() if len(found) == totals[key])

    def search(self, embedding_contract: str, vector: list[float], scope: Scope, limit: int,
               representation_ids: Collection[str] | None = None) -> list[tuple[str, float]]:
        """Representations by their best part, most similar first (`limit` representations)."""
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
            must.append(models.FieldCondition(key="representation_id",
                                              match=models.MatchAny(any=list(representation_ids))))
        with self._lock:
            if not self._client.collection_exists(name):
                raise SpaceMissing(name)
            response = _bounded(self._client.query_points_groups, name, group_by="representation_id", query=vector,
                                query_filter=models.Filter(must=must), limit=limit, group_size=1,
                                with_payload=["representation_id"])
        hits = [(str(group.id), group.hits[0].score) for group in response.groups if group.hits]
        return sorted(hits, key=lambda item: -item[1])

    def remove_publication(self, publication_id: str) -> None:
        """Retention: drop the publication from every point; points left without publications are deleted."""
        for name in self._collections():
            with self._changing(name):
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

    def remove(self, representation_ids: Collection[str],
               unused: Callable[[Collection[str]], set[str]] | None = None) -> None:
        """Delete the representations' points. `unused` (cleanup of released publications) is asked again under
        each space's membership lock, at the deletion: a representation a newer publication brought back is kept
        (its vector write waits for this lock and is not deleted afterwards)."""
        wanted = list(set(representation_ids))
        if not wanted:
            return
        for name in self._collections():
            with self._changing(name):
                ids = sorted(unused(wanted)) if unused is not None else wanted
                for start in range(0, len(ids), _BATCH):
                    self._client.delete(name, models.FilterSelector(filter=models.Filter(must=[models.FieldCondition(
                        key="representation_id", match=models.MatchAny(any=ids[start:start + _BATCH]))])), wait=True)

    def remove_document(self, document_id: str) -> None:
        """Delete the document's points under each space's membership lock: a late write that passed its check
        finishes first and is deleted here; one that checks after sees the deletion (`accepts`)."""
        for name in self._collections():
            with self._changing(name):
                self._client.delete(name, models.FilterSelector(filter=models.Filter(must=[models.FieldCondition(
                    key="document_id", match=models.MatchValue(value=document_id))])), wait=True)
