"""Index writing of a publication (contract 4.2, 5.1; plans P-06, P-07, P-12; module `search`, called by the
`publish` worker).

`represent` → lexical channel → dense channel per embedding space, all into the `preparing` publication:
- Representations come from the type bundles (`element_types.represent`), plus the generated section summaries
  and document overview (`search.overview`, never fact evidence); memberships carry the generation's element refs
  and quality and the document's validity.
- Lexical (required channel, C-4: basic publication on BM25): one entry per representation; verified by counting
  the stored entries of the publication's representations.
- Dense (optional channels): every embedding space decided for the document (contract 1.10 rule 5: the
  document's selected models, else the default model; none decided → BM25 only). An existing record and point of
  the same representation in the space (all its parts) is reused; a representation the space's model cannot take
  whole is split in that space only into parts, one vector each (`search.embedding`); a missing vector of an
  input already embedded in the space (same part `embedding_input_hash`) is copied; only the rest is embedded,
  in the adapter's batch size. The channel is `ready` only when every representation has all its parts. A failing
  space is recorded `failed` with its error and does not stop the others or the publication.
All writes are idempotent, so a retried job resumes without embedding again.
"""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from indexer.contract.capabilities import SearchChannel
from indexer.contract.common import DocumentId, Generation
from indexer.contract.documents import Document
from indexer.contract.errors import make_error
from indexer.contract.model import Element
from indexer.contract.model_refs import TaskType
from indexer.contract.publication import (
    ChannelPublication,
    PublicationEmbeddingSpace,
    PublicationManifest,
)
from indexer.contract.search import EmbeddingRecord, Representation, RepresentationMembership
from indexer.contract.values import CharSpan, ElementRange, ElementRef
from indexer.element_types import BundleRegistry, default_registry
from indexer.element_types.bundle import element_ref
from indexer.element_types.represent import represent_elements
from indexer.failures import error_of
from indexer.search.embedding import embedding_parts, length_error, record_hash, smaller_limit, space_limit
from indexer.search.lexical_index import LexicalEntry, LexicalIndex
from indexer.search.overview import GENERATED_KINDS, OverviewAnalysis, OverviewWriter
from indexer.search.vector_index import QdrantVectorIndex, VectorPoint
from indexer.store.errors import store_error
from indexer.store.jobs.interface import JobFence
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore


def _first_told(pairs: Sequence[tuple[Representation, OverviewAnalysis]]) -> dict[str, OverviewAnalysis]:
    """The analysis of each representation id in the order of preference (`IndexWriter._earlier`: this publication,
    then the latest earlier ones): the first found stands, as for the overview that is reused with it."""
    told: dict[str, OverviewAnalysis] = {}
    for item, analysis in pairs:
        told.setdefault(item.representation_id, analysis)
    return told


@dataclass
class SearchIndexes:
    lexical: LexicalIndex
    vectors: QdrantVectorIndex | None = None  # no vector store configured: BM25 only

    def remove(self, representation_ids, unused=None) -> None:
        """Drop index entries. For a released publication's representations pass `unused`
        (`PublicationStore.unused_representations`): each index asks it again at its deletion boundary, so a
        representation a newer publication uses again keeps its entries."""
        self.lexical.remove(representation_ids, unused)
        if self.vectors is not None:
            self.vectors.remove(representation_ids, unused)

    def remove_document(self, document_id: DocumentId) -> None:
        self.lexical.remove_document(document_id)
        if self.vectors is not None:
            self.vectors.remove_document(document_id)


def _plan(parts) -> list[tuple[str, int, int]]:
    return [(part.input_hash, part.start, part.end) for part in parts]


def generation_elements(models: ModelStore, document_id: DocumentId, generation: Generation) -> list[Element]:
    elements, cursor = [], None
    while True:
        page = models.list_elements(document_id, generation, cursor=cursor, limit=500)
        elements += page.items
        if not page.continuation.has_more:
            return elements
        cursor = page.continuation.next_cursor


@dataclass
class IndexWriter:
    publication: PublicationStore
    models: ModelStore
    indexes: SearchIndexes
    gateway: Any = None  # model_gateway.ModelGateway (decide_embeddings, embedding_contract, run)
    clock: Callable[[], datetime] | None = None
    registry: BundleRegistry | None = None
    checkpoint: Callable[[], object] | None = None  # renews the job lease between generation calls
    # the text the overview reads of the generation's tables (their header and first rows, contract 2.10 #51)
    table_texts: Callable[[Sequence[Element]], Mapping[str, str]] | None = None

    def _now(self) -> datetime:
        from indexer.store.base import utc_now
        return (self.clock or utc_now)()

    def index(self, manifest: PublicationManifest, document: Document, fence: JobFence) -> PublicationManifest:
        representations = self.represent(manifest, document, fence)
        manifest = self.index_lexical(manifest, representations, fence)
        return self.index_dense(manifest, representations, document, fence)

    def represent(self, manifest: PublicationManifest, document: Document, fence: JobFence) -> list[Representation]:
        elements = generation_elements(self.models, manifest.document_id, manifest.generation)
        registry = self.registry or default_registry()
        by_id = {element.element_id: element for element in elements}

        ranges: dict = {}  # representation id → element id → the range of the element's text it holds

        def ref(item: Representation, element_id: str) -> ElementRef:
            held = ranges.get(item.representation_id, {}).get(element_id)
            found = element_ref(by_id[element_id])
            return found if held is None else found.model_copy(update={"range": ElementRange(
                kind="char_span", char_span=CharSpan(start=held[0], end=held[1]))})

        def membership(item: Representation) -> RepresentationMembership:
            return RepresentationMembership(
                publication_id=manifest.publication_id, representation_id=item.representation_id,
                element_refs=[ref(item, element_id) for element_id in item.element_ids],
                quality_status=by_id[item.element_ids[0]].quality_status, validity=document.validity,
                effective_date=document.effective_date, semantic_type=told(item).semantic_type,
                language=told(item).language)

        def told(item: Representation) -> OverviewAnalysis:  # what was told with this overview (nothing otherwise)
            return writer.analysis_of.get(item.representation_id, OverviewAnalysis())

        def record(item: Representation) -> None:  # a generated one, kept at once (recording again is a no-op)
            self.publication.record_representations(manifest.publication_id, [item], [membership(item)], fence)

        overview = self.models.get_overview(manifest.document_id, manifest.generation)
        representations = represent_elements(elements, registry.get,
                                            self.models.list_relations(manifest.document_id, manifest.generation),
                                            ranges)
        texts = self.table_texts(elements) if self.table_texts is not None else None
        earlier: list[tuple[Representation, OverviewAnalysis]] = []  # read once, in one order, for both uses

        def made_before() -> list[tuple[Representation, OverviewAnalysis]]:
            if not earlier:
                earlier.extend(self._earlier_generated(manifest))
            return earlier
        writer = OverviewWriter(self.gateway, lambda: [item for item, _ in made_before()], self.checkpoint, record,
                                texts, analyses=lambda: _first_told(made_before()))
        representations += writer.write(document, elements, overview.title if overview else None)
        memberships = [membership(item) for item in representations]
        for start in range(0, max(len(representations), 1), 500):
            self.publication.record_representations(manifest.publication_id, representations[start:start + 500],
                                                    memberships[start:start + 500], fence)
        # The publication's representation set is its memberships: what an interrupted earlier attempt recorded
        # (generated summaries kept as they were made) stays a member, so it is indexed with the rest even when
        # this attempt did not make it again (a model since unset, a failed call). Members are never dropped.
        made = {item.representation_id for item in representations}
        kept = [item.representation_id for item in self.publication.list_memberships(manifest.publication_id)
                if item.representation_id not in made]
        if kept:
            representations += list(self.publication.get_representations(kept).values())
        return representations

    def _earlier_generated(self, manifest: PublicationManifest) -> list[tuple[Representation, OverviewAnalysis]]:
        """The generated representations already made for the document — by a retried job in this publication, or in
        its earlier publications (reused by their input digest, `search.overview`) — each with the analysis its own
        membership in that publication holds. The representation and its analysis are one choice: the same
        representation id in two publications has the membership of the first publication it is found in (the
        order of `_earlier`), null included."""
        found: list[tuple[Representation, OverviewAnalysis]] = []
        for publication in self._earlier(manifest):  # in the order of preference
            members = {member.representation_id: member
                       for member in self.publication.list_memberships(publication.publication_id)}
            for item in self.publication.representations_of_kinds(publication.publication_id,
                                                                  [kind.value for kind in GENERATED_KINDS]):
                member = members.get(item.representation_id)
                found.append((item, OverviewAnalysis(member.language, member.semantic_type) if member is not None
                              else OverviewAnalysis()))
        return found

    def _earlier(self, manifest: PublicationManifest) -> list[PublicationManifest]:
        """The publications whose generated representations may be reused: this one (a retried job), then the
        latest earlier ones."""
        listed = self.publication.list_for_document(manifest.document_id)  # in generation order
        return ([item for item in listed if item.publication_id == manifest.publication_id]
                + [item for item in reversed(listed) if item.publication_id != manifest.publication_id])[:4]

    def _generated(self, manifest: PublicationManifest) -> list[Representation]:
        """The generated representations already made for the document (`_earlier_generated`)."""
        return [item for item, _ in self._earlier_generated(manifest)]

    def index_lexical(self, manifest: PublicationManifest, representations: list[Representation],
                      fence: JobFence) -> PublicationManifest:
        # In the publication's write guard: the document is not deleted, the publication still prepares and the
        # job holds its lease — a late writer after a deletion writes nothing (the entries reference the stored
        # representations, so a removed representation cannot come back either).
        with self.publication.write_guard(manifest.publication_id, fence):
            self.indexes.lexical.add([LexicalEntry.of(item) for item in representations])
        count = self.indexes.lexical.count([item.representation_id for item in representations])
        members = len(self.publication.list_memberships(manifest.publication_id))
        ready = count == len(representations) == members  # every member of the publication is indexed
        return self.publication.record_channel(manifest.publication_id, ChannelPublication(
            channel=SearchChannel.LEXICAL, required=True, state="ready" if ready else "failed", item_count=count,
            verified_at=self._now(), **({} if ready else {"error": make_error(
                "INTERNAL_ERROR", "the lexical index does not hold every representation")})), fence)

    def _decisions(self, document: Document) -> list:
        if self.indexes.vectors is None or not hasattr(self.gateway, "decide_embeddings"):
            return []
        from indexer.model_gateway import ModelCall, ModelError

        call = ModelCall(TaskType.EMBEDDING, document.data_policy, (document.document_id,),
                         document_selection=document.model_selection, phase="processing")
        try:
            return [(decision, call) for decision in self.gateway.decide_embeddings(call)]
        except ModelError:
            return []  # no embedding model decided for the document: basic publication on BM25 (C-4)

    def index_dense(self, manifest: PublicationManifest, representations: list[Representation],
                    document: Document, fence: JobFence) -> PublicationManifest:
        seen: set[str] = set()
        for decision, call in self._decisions(document):
            info = self.gateway.embedding_space(decision)
            space = info.embedding_contract
            if space in seen:
                continue
            seen.add(space)
            try:
                count = self._index_space(manifest, representations, decision, call, info, fence)
            except Exception as error:  # isolate the space (contract 1.10 rule 5); the store's fence still holds
                from indexer.store.errors import StoreError
                if isinstance(error, StoreError) and error.code in {"STALE_WORKER", "DOCUMENT_NOT_FOUND"}:
                    raise
                manifest = self.publication.record_channel(manifest.publication_id, ChannelPublication(
                    channel=SearchChannel.DENSE, embedding_contract=space, required=False, state="failed",
                    item_count=0, error=error_of(error, "the embedding space could not be indexed")), fence)
                continue
            ready = count == len(representations)
            self.publication.record_embedding_space(manifest.publication_id, PublicationEmbeddingSpace(
                embedding_model_id=info.embedding_model_id, embedding_contract=space, document_model=info.model,
                document_connection_version=info.connection_version, query_model=info.model,
                query_connection_version=info.connection_version), fence)
            manifest = self.publication.record_channel(manifest.publication_id, ChannelPublication(
                channel=SearchChannel.DENSE, embedding_contract=space, required=False,
                state="ready" if ready else "failed", item_count=count, verified_at=self._now(),
                **({} if ready else {"error": make_error("INTERNAL_ERROR", "the space misses representations")})),
                fence)
        return manifest

    def _index_space(self, manifest: PublicationManifest, representations: list[Representation], decision, call,
                     info, fence: JobFence) -> int:
        """Embed the publication's representations into one space. A representation the model cannot take whole
        is split for this space only (`embedding_parts`, no content cut) and gets one vector per part; parts are
        embedded in the adapter's batches. Returns the representations stored with all their parts."""
        vectors = self.indexes.vectors
        space, dimension = info.embedding_contract, info.dimension_count
        vectors.ensure_space(space, dimension)
        ids = [item.representation_id for item in representations]
        records = self.publication.embedding_records(space, ids)
        recorded = self.publication.embedding_splits(space, ids)
        stored = vectors.stored(space, ids)
        # A representation with a record has a fixed split plan (the limit it was split with): retries and later
        # publications split it the same way; a lowered limit applies to new plans only.
        fixed: dict[str, list] = {}
        for item in representations:
            key = item.representation_id
            if key in records:
                fixed[key] = embedding_parts(item, recorded.get(key))
                if record_hash(fixed[key]) != records[key].embedding_input_hash:
                    raise store_error("INTERNAL_ERROR", "a recorded split plan does not reproduce its input hash")
        reused = [key for key in fixed if key in stored and stored[key].matches(_plan(fixed[key]))]
        pending = [item for item in representations if item.representation_id not in reused]
        limit = space_limit(info.max_input_bytes, self.publication.space_input_limit(space))
        while True:
            parts = {item.representation_id: fixed.get(item.representation_id) or embedding_parts(item, limit)
                     for item in pending}
            known = vectors.find_vectors(space, {part.input_hash for found in parts.values() for part in found})
            missing = list({part.input_hash: part for found in parts.values() for part in found
                            if part.input_hash not in known}.values())
            if not missing:
                break
            try:
                result = self.gateway.embed_documents(decision, call, [part.text for part in missing])
            except Exception as error:
                fixed_hashes = {part.input_hash for found in fixed.values() for part in found}
                new_texts = [part.text for part in missing if part.input_hash not in fixed_hashes]
                lower = smaller_limit(new_texts) if length_error(error) and new_texts else None
                if lower is None:
                    raise  # not a length error, or only fixed plans failed: they are not split again
                limit = self.publication.lower_space_input_limit(space, lower)  # adaptive split for new plans
                continue
            for part, vector in zip(missing, result.value, strict=True):
                known[part.input_hash] = vector
            break
        new_points = [VectorPoint(item.representation_id, item.document_id, known[part.input_hash], part.input_hash,
                                  item.kind.value, str(item.element_type), item.page_numbers,
                                  item.excluded_from_fact_search, part.index, len(parts[item.representation_id]),
                                  part.start, part.end)
                      for item in pending for part in parts[item.representation_id]]
        new_plans = [item for item in pending if item.representation_id not in records and parts[item.representation_id]]
        self.publication.record_embeddings([EmbeddingRecord(
            representation_id=item.representation_id, embedding_model_id=info.embedding_model_id,
            embedding_contract=space, embedding_input_hash=record_hash(parts[item.representation_id]),
            dimension_count=dimension) for item in new_plans], fence,
            split_bytes={item.representation_id: limit for item in new_plans})
        publication_id = manifest.publication_id

        def accepts() -> bool:  # a late write (deleted document, released publication, lost lease) writes nothing
            return self.publication.writable(publication_id, fence)

        vectors.upsert(space, publication_id, new_points, reused, accepts=accepts,
                       memberships=self.publication.member_publications)
        return vectors.count(space, publication_id)
