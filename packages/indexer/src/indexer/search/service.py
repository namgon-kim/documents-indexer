"""Search service (contract 5.3–5.5, 4.4; plans P-09, P-12, P-14, P-15). Internal: the `search` tool (6.3) of
the next stage calls it; there is no standalone search endpoint (10.2).

Read snapshots (`capture_snapshot`): the documents the requester can access when the run starts (`access.can_access`)
are the fixed upper bound; the store pins each one's active publication and scope values in one transaction, and
the embedding spaces come from the question's (or the default) embedding models with their query encoders.

Every search, before any channel runs (4.9 사전 필터):
1. the snapshot's documents are re-judged with current values through the request's `AccessFilter`
   (`access.filter_allows`: deletion, front-end scope, approval, owner, parent, excluded ids — current; the
   requested scope on snapshot-time values) and the document part of `SearchFilter` (snapshot-time collection,
   tags, validity; default validity `effective` only, 5.1);
2. the remaining documents give the `Scope`: their visible publications plus the representation conditions;
3. every channel generates candidates inside that scope only — the lexical engine joins it in its queries, the
   vector index filters by it inside Qdrant. Access attributes are not copied into index payloads, so a
   deletion, approval change or access-tag change blocks the document on the very next call (no reflection lag,
   `excluded_document_ids` only carries the run's own exclusions). Counts are taken from these candidates only.

Ranked (`mode = ranked`, 5.5): lexical once + dense once per distinct `embedding_contract` with the snapshot's
query encoder (version-pinned), fused by rank (RRF k=60) and grouped by element; candidates holding the query's
identifiers come first; optional reranking reads only candidates of documents still allowed (deletion, access and
approval on current values), and is skipped (`reranked_count = null`) when no reranking model fits the policy.
A failing space or channel is reported in `channels_used` and makes the outcome partial, never empty.

Exact match (`mode = exact_match`, 5.4): every representation in scope whose letters-and-digits skeleton holds the
value (identifiers: also equal canonical identifier) is a candidate — no ranking, no truncation; occurrences are
counted on the document model (element text, or table cells for grid tables, never both), results are paged by a
cursor bound to the snapshot, the conditions, the result unit and the requester.
"""
import json
import logging
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import pairwise
from typing import Any

from indexer.access import (
    DocumentFacts,
    build_access_filter,
    can_access,
    filter_allows,
    has_permission,
    permission_denied_error,
)
from indexer.contract.access import AccessFilterRequested
from indexer.contract.base import canonical_hash
from indexer.contract.capabilities import SearchChannel
from indexer.contract.common import (
    DocumentId,
    ModelId,
    Permission,
    PublicationId,
    RequestContext,
    access_fingerprint,
)
from indexer.contract.documents import DocumentFormat, Validity, reading_format
from indexer.contract.enums import ElementType
from indexer.contract.errors import Error, make_error
from indexer.contract.model import Element
from indexer.contract.model_refs import TaskType
from indexer.contract.publication import EmbeddingSpace, ReadSnapshot
from indexer.contract.search import (
    ChannelExecution,
    ExactMatchCondition,
    ExactMatchCoverage,
    Normalization,
    Occurrence,
    SearchCounts,
    SearchHit,
    SearchRequest,
    SearchResponse,
)
from indexer.contract.source_units import EvidenceKind, SourceUnitKind
from indexer.contract.values import (
    CellRange,
    CharSpan,
    Completeness,
    Continuation,
    CoverageGapReason,
    ElementPurpose,
    ElementRange,
    Page,
    SourceRange,
)
from indexer.element_types import default_registry
from indexer.element_types.boundaries import unread_pages
from indexer.element_types.bundle import element_ref
from indexer.element_types.represent import NOT_FACT_ROLES, NOT_REPRESENTED_ROLES, TextRun, text_runs
from indexer.embedding_input import split_text_ranges
from indexer.failures import error_of
from indexer.observability import log_event
from indexer.search.boundary import with_boundary_context
from indexer.search.embedding import length_error, smaller_limit, space_limit
from indexer.search.fusion import (
    DEFAULT_RERANK_TOP_N,
    DEFAULT_RETRIEVAL_TOP_N,
    XLSX_RERANK_TOP_N,
    XLSX_RETRIEVAL_TOP_N,
    reciprocal_rank_fusion,
)
from indexer.search.indexing import SearchIndexes
from indexer.search.lexical_rules import (
    identifiers,
    lexical_search,
    prioritize_identifiers,
    words,
)
from indexer.search.overview import GENERATED_KINDS
from indexer.search.scope import Scope
from indexer.store.base import decode_cursor, encode_cursor, utc_now
from indexer.store.documents.interface import DocumentStore
from indexer.store.errors import StoreError
from indexer.store.model.coordinates import table_origin
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore, SnapshotDocument
from openpyxl.utils import get_column_letter

LOG = logging.getLogger("indexer.search")
RERANK_CHARS = 2000  # the part of a candidate the reranker reads (its matched lines, `focused_excerpt`)
MATCHED_KEYS = 3  # representations of one element that locate its match (rows of a table, chunks of a text)
DEFAULT_VALIDITY = (Validity.EFFECTIVE, Validity.UNKNOWN)
EXCERPT_CHARS = 600
EXACT_MATCH = "search.exact_match"
# Evidence kinds that can carry a value an exact match looks for (structure, connections and visual content
# cannot).
TEXT_EVIDENCE = frozenset({EvidenceKind.BODY_TEXT, EvidenceKind.TABLE_VALUE, EvidenceKind.CHART_VALUE,
                           EvidenceKind.IMAGE_TEXT, EvidenceKind.FORM_VALUE, EvidenceKind.FORMULA,
                           EvidenceKind.DATASET_ROW, EvidenceKind.ATTACHMENT_CONTENT})


class SearchError(Exception):
    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error

    @property
    def code(self) -> str:
        return self.error.code


def _fail(code: str, message: str) -> SearchError:
    return SearchError(make_error(code, message))


@dataclass(frozen=True)
class Target:
    document_id: DocumentId
    publication_id: PublicationId
    generation: int
    format: DocumentFormat


@dataclass
class SearchService:
    documents: DocumentStore
    publication: PublicationStore
    models: ModelStore
    indexes: SearchIndexes
    gateway: Any = None  # model_gateway.ModelGateway
    clock: Callable[[], datetime] = utc_now
    datasets: Any = None  # datasets.access.DatasetAccess: cells of dataset tables (exact match reads them)

    # --- snapshots ---------------------------------------------------------------------------------------------

    def _facts(self, document_id: DocumentId) -> DocumentFacts | None:
        record = self.documents.get_document(document_id)
        return DocumentFacts(record.document, record.deleted_at) if record else None

    def _parent(self, facts: DocumentFacts) -> DocumentFacts | None:
        link = facts.document.parent
        return self._facts(link.document_id) if link else None

    def _spaces(self, context: RequestContext, model_ids: Sequence[ModelId] | None) -> list[EmbeddingSpace]:
        if self.indexes.vectors is None or not hasattr(self.gateway, "decide_embeddings"):
            if model_ids:
                raise _fail("CAPABILITY_UNAVAILABLE", "no vector index is configured")
            return []
        from indexer.model_gateway import ModelCall, ModelError

        call = ModelCall(TaskType.EMBEDDING, context.data_policy,
                         request_selection={TaskType.EMBEDDING: list(model_ids)} if model_ids else None)
        try:
            decisions = self.gateway.decide_embeddings(call)
        except ModelError as error:
            if model_ids:
                raise SearchError(error.error) from error
            return []  # no default embedding model: the snapshot uses the lexical channel only
        # Every selected model stays in the snapshot (the request may name any of them, 5.3); models sharing an
        # `embedding_contract` are searched once (`_ranked`).
        spaces: dict[str, EmbeddingSpace] = {}
        for decision in decisions:
            info = self.gateway.embedding_space(decision)
            spaces.setdefault(info.embedding_model_id, EmbeddingSpace(
                embedding_model_id=info.embedding_model_id, embedding_contract=info.embedding_contract,
                query_model=info.model, query_connection_version=info.connection_version))
        return list(spaces.values())

    def capture_snapshot(self, context: RequestContext, embedding_model_ids: Sequence[ModelId] | None = None,
                         *, expires_at: datetime | None = None) -> ReadSnapshot:
        if not has_permission(context, Permission.DOCUMENT_SEARCH):
            raise SearchError(permission_denied_error())
        spaces = self._spaces(context, embedding_model_ids)

        def accessible(document) -> bool:
            facts = DocumentFacts(document)
            return can_access(context, None, facts, self._parent(facts))

        ids, cursor = [], None
        while True:
            page = self.documents.list_documents(accessible, cursor, 500,
                                                 conditions={"snapshot": access_fingerprint(context)})
            ids += [document.document_id for document in page.items]
            if not page.continuation.has_more:
                break
            cursor = page.continuation.next_cursor
        def still_accessible(document_id: DocumentId) -> bool:  # inside the capture transaction (4.4)
            facts = self._facts(document_id)
            return facts is not None and can_access(context, None, facts, self._parent(facts))

        return self.publication.capture_snapshot(context, spaces, ids, expires_at, still_accessible)

    # --- common pre-filter -------------------------------------------------------------------------------------

    def _snapshot(self, request: SearchRequest) -> ReadSnapshot:
        context = request.request_context
        if not has_permission(context, Permission.DOCUMENT_SEARCH):
            raise SearchError(permission_denied_error())
        try:
            snapshot = self.publication.get_snapshot(request.snapshot_id)
        except StoreError as error:
            raise SearchError(error.error) from error
        if snapshot is None or access_fingerprint(snapshot.request_context) != access_fingerprint(context):
            raise _fail("RESOURCE_NOT_FOUND", "the snapshot does not exist for this requester")
        return snapshot

    def _targets(self, snapshot: ReadSnapshot, request: SearchRequest) -> list[Target]:
        search_filter = request.filter
        requested = AccessFilterRequested(
            collection_ids=search_filter.collection_ids if search_filter else None,
            document_ids=search_filter.document_ids if search_filter else None,
            tags=search_filter.tags_any if search_filter else None)
        access_filter = build_access_filter(request.request_context, requested, ())
        validity = set(search_filter.include_validity or DEFAULT_VALIDITY) if search_filter else set(DEFAULT_VALIDITY)
        targets = []
        for row in self.publication.snapshot_documents(snapshot.snapshot_id):
            visibility = row.visibility
            if row.publication_id is None or visibility.visible_generation is None:
                continue  # accessible but not published: in the document list, not in content search (4.4)
            facts = self._facts(visibility.document_id)
            if facts is None:
                continue
            at_snapshot = facts.document.model_copy(update={"collection_id": visibility.collection_id,
                                                            "tags": visibility.tags})
            if not filter_allows(access_filter, facts, self._parent(facts), at_snapshot):
                continue
            if not self._document_filter(row, validity, search_filter):
                continue
            targets.append(Target(visibility.document_id, row.publication_id, visibility.visible_generation,
                                  facts.document.format))
        return targets

    @staticmethod
    def _document_filter(row: SnapshotDocument, validity: set, search_filter) -> bool:
        visibility = row.visibility
        if visibility.validity not in validity:
            return False
        if search_filter is None:
            return True
        if search_filter.tags_all and not set(search_filter.tags_all) <= set(visibility.tags):
            return False
        effective_on = search_filter.effective_on
        return effective_on is None or visibility.effective_date is None or visibility.effective_date <= effective_on

    def _scope(self, request: SearchRequest, targets: list[Target]) -> Scope:
        search_filter = request.filter
        kinds = tuple(kind.value for kind in request.representation_kinds) if request.representation_kinds else None
        sections = None
        if search_filter and search_filter.section_refs is not None:
            by_document = {target.document_id: target for target in targets}
            sections = set()
            for ref in search_filter.section_refs:
                target = by_document.get(ref.document_id)
                if target is None or ref.generation != target.generation:
                    continue  # another document's or generation's section is not this section (5.3)
                sections |= self._section_tree(target, ref.element_id)
        return Scope(
            publication_ids=tuple(target.publication_id for target in targets), kinds=kinds,
            element_types=tuple(item.value for item in search_filter.element_types)
            if search_filter and search_filter.element_types else None,
            page_range=(search_filter.page_range.start, search_filter.page_range.end)
            if search_filter and search_filter.page_range else None,
            quality_statuses=tuple(item.value for item in search_filter.quality_statuses)
            if search_filter and search_filter.quality_statuses else None,
            section_element_ids=tuple(sorted(sections)) if sections is not None else None,
            # Generated kinds are kept out of fact search (5.1): only a request naming nothing but them reaches them.
            include_excluded=bool(kinds) and set(kinds) <= {kind.value for kind in GENERATED_KINDS})

    def _section_tree(self, target: Target, section_id: str) -> set[str]:
        page = self.models.list_elements(target.document_id, target.generation, element_type=ElementType.SECTION,
                                         limit=10_000)
        children: dict[str | None, list[str]] = {}
        for element in page.items:
            children.setdefault(element.parent_element_id, []).append(element.element_id)
        if section_id not in {element.element_id for element in page.items}:
            return set()
        found, pending = set(), [section_id]
        while pending:
            current = pending.pop()
            found.add(current)
            pending += children.get(current, [])
        return found

    def search(self, request: SearchRequest) -> SearchResponse:
        snapshot = self._snapshot(request)
        targets = self._targets(snapshot, request)
        scope = self._scope(request, targets)
        response = (self._ranked(request, snapshot, targets, scope) if request.mode == "ranked"
                    else self._exact(request, snapshot, targets, scope))
        hits = with_boundary_context(response.hits.items, self.models.get_element, self._elements,
                                     lambda element, by_id: _in_scope(element, scope, by_id),
            lambda document_id, generation: unread_pages(self.models.list_source_units(document_id, generation),
                                                         self.models.get_evidence_coverage(document_id, generation)))
        return response.model_copy(update={"hits": response.hits.model_copy(update={"items": hits})})

    def _elements(self, document_id: str, generation: int) -> list[Element]:
        """Every element of one document generation."""
        elements: list[Element] = []
        cursor = None
        while True:
            listed = self.models.list_elements(document_id, generation, cursor=cursor, limit=1000)
            elements += listed.items
            if not listed.continuation.has_more:
                return elements
            cursor = listed.continuation.next_cursor

    # --- ranked ------------------------------------------------------------------------------------------------

    def _limits(self, request: SearchRequest, targets: list[Target]) -> tuple[int, int]:
        ids = request.filter.document_ids if request.filter else None
        if ids and len(ids) == 1 and len(targets) == 1 and reading_format(targets[0].format) == DocumentFormat.XLSX:
            return XLSX_RETRIEVAL_TOP_N, XLSX_RERANK_TOP_N
        return DEFAULT_RETRIEVAL_TOP_N, DEFAULT_RERANK_TOP_N

    def _query_vectors(self, space: EmbeddingSpace, request: SearchRequest, snapshot: ReadSnapshot
                       ) -> list[list[float]]:
        """The query's vectors in the space: one, or one per part when the space's model cannot take the query
        whole (split like a representation, `search.embedding`; nothing cut)."""
        from indexer.model_gateway import ModelCall

        call = ModelCall(TaskType.EMBEDDING, request.request_context.data_policy)
        decision = self.gateway.pinned(call, space.query_model, space.query_connection_version,
                                       space.embedding_contract)
        # The run's query split is fixed with its snapshot: limits learned after the capture do not change it; a
        # length error during the run lowers the run's own limit (recorded per snapshot) and the space's limit for
        # later snapshots and new split plans.
        contract = space.embedding_contract
        limit = space_limit(self.gateway.embedding_space(decision).max_input_bytes,
                            self.publication.space_input_limit(contract, snapshot.captured_at))
        limit = space_limit(limit, self.publication.snapshot_input_limit(snapshot.snapshot_id, contract))
        while True:
            parts = [part for part, _, _ in split_text_ranges(request.query, max_bytes=limit)]
            try:  # the query encoder, in the adapter's batches like document inputs
                return self.gateway.embed_texts(decision, call, parts, query=True).value
            except Exception as error:
                lower = smaller_limit(parts) if length_error(error) else None
                if lower is None:
                    raise
                limit = self.publication.lower_snapshot_input_limit(snapshot.snapshot_id, contract, lower)
                self.publication.lower_space_input_limit(contract, lower)

    def _ranked(self, request: SearchRequest, snapshot: ReadSnapshot, targets: list[Target],
                scope: Scope) -> SearchResponse:
        retrieval_top_n, rerank_top_n = self._limits(request, targets)
        channels = set(request.channels or (SearchChannel.LEXICAL, SearchChannel.DENSE))
        manifests = {target.publication_id: self.publication.get(target.publication_id) for target in targets}
        executions: list[ChannelExecution] = []
        rankings: dict[str, list[str]] = {}
        texts: dict[str, str] = {}

        def split(channel: SearchChannel, contract: str | None) -> tuple[list[Target], list[Target], Error | None]:
            """The targets whose publication indexed the channel (`ready`), failed to (`failed`, with the first
            recorded error); a publication without the channel or space is not a target of it (5.5)."""
            ready, failed, errors = [], [], []
            for target in targets:
                manifest = manifests.get(target.publication_id)
                entry = next((item for item in (manifest.channels if manifest else ())
                              if item.channel == channel and item.embedding_contract == contract), None)
                if entry is None or entry.state == "not_applicable":
                    continue
                if entry.state == "ready":
                    ready.append(target)
                else:
                    failed.append(target)
                    errors.append(entry.error)
            return ready, failed, next((error for error in errors if error is not None), None)

        def run(channel: SearchChannel, name: str, contract: str | None,
                search: Callable[[Scope], list[str]]) -> None:
            ready, failed, failure = split(channel, contract)

            def done(outcome: str, error: Error | None = None, completed: Sequence[Target] = ()) -> None:
                executions.append(ChannelExecution(
                    channel=channel, embedding_contract=contract, outcome=outcome,
                    target_ranges=_ranges(ready + failed), completed_ranges=_ranges(completed),
                    **({"error": error} if error else {})))

            if not targets:
                done("empty")  # nothing in scope: no candidate exists anywhere
                return
            if not ready and not failed:
                done("not_applicable")  # no document in scope is indexed in this channel or space
                return
            failure = failure or make_error("DEPENDENCY_UNAVAILABLE", "the channel is not indexed for some documents")
            if not ready:
                done("error", failure)
                return
            try:
                keys = search(replace(scope, publication_ids=tuple(target.publication_id for target in ready)))
            except Exception as error:  # noqa: BLE001 - a channel's failure is its error, never an empty result
                done("error", error_of(error, f"the {name} channel could not be searched"))
                return
            rankings[name] = keys
            if failed:
                done("partial", failure, ready)
            else:
                done("ok" if keys else "empty", completed=ready)

        if SearchChannel.LEXICAL in channels:
            def lexical(ready_scope: Scope) -> list[str]:
                hits = lexical_search(self.indexes.lexical.scoped(ready_scope), request.query, retrieval_top_n)
                texts.update({key: text for key, _, text in hits})
                return [key for key, _, _ in hits]
            run(SearchChannel.LEXICAL, "lexical", None, lexical)
        if SearchChannel.DENSE in channels:
            wanted = set(request.embedding_model_ids or ())
            spaces = [space for space in snapshot.embedding_spaces
                      if not wanted or space.embedding_model_id in wanted]
            if wanted - {space.embedding_model_id for space in snapshot.embedding_spaces}:
                raise _fail("INVALID_REQUEST", "embedding models must be among the snapshot's spaces (5.3)")
            done_spaces = set()
            for space in spaces:
                if space.embedding_contract in done_spaces:
                    continue  # the same space under another model id is searched once (5.5)
                done_spaces.add(space.embedding_contract)

                def dense(ready_scope: Scope, space=space) -> list[str]:
                    ids = (self.indexes.lexical.scoped(ready_scope).members()
                           if ready_scope.needs_membership_ids else None)
                    best: dict[str, float] = {}  # each representation once, by its best part and query part
                    for vector in self._query_vectors(space, request, snapshot):
                        for key, score in self.indexes.vectors.search(space.embedding_contract, vector, ready_scope,
                                                                      retrieval_top_n, ids):
                            best[key] = max(score, best.get(key, score))
                    return [key for key, _ in sorted(best.items(), key=lambda item: -item[1])][:retrieval_top_n]
                run(SearchChannel.DENSE, f"dense:{space.embedding_contract}", space.embedding_contract, dense)
        for channel in channels - {SearchChannel.LEXICAL, SearchChannel.DENSE}:
            executions.append(ChannelExecution(channel=channel, outcome="not_applicable", target_ranges=[],
                                               completed_ranges=[]))

        # Every fused candidate is grouped by element and the identifiers are protected before the cut (5.5):
        # an exact identifier the lexical channel found is never dropped by the rank fusion of other channels.
        fused = reciprocal_rank_fusion(list(rankings.values()),
                                       max(sum(len(item) for item in rankings.values()), 1))
        matched = {key: [name.split(":")[0] for name, ranking in rankings.items() if key in ranking]
                   for key, _ in fused}
        representations = self.publication.get_representations([key for key, _ in fused])
        texts.update({key: item.text for key, item in representations.items()})
        by_publication = {target.document_id: target.publication_id for target in targets}
        memberships = self.publication.memberships_of(
            [(by_publication[item.document_id], key) for key, item in representations.items()
             if item.document_id in by_publication])
        # Group by element handle (5.5): the best-ranked representation stands for its element.
        candidates: dict[tuple, dict] = {}
        read: dict[tuple, Element | None] = {}

        def element_at(handle: tuple) -> Element | None:
            if handle not in read:
                read[handle] = self.models.get_element(*handle)
            return read[handle]

        # a representation of a run holds several elements: the parts the scope admits, each with its own words
        part_scope = replace(scope, section_element_ids=None)  # sections are the representation's (one for a run)
        query_words = [word.casefold() for word in words(request.query)]
        for key, score in fused:
            item = representations.get(key)
            member = memberships.get((by_publication.get(item.document_id), key)) if item else None
            if member is None:
                continue
            parts = []
            for ref in member.element_refs:
                handle = (ref.document_id, ref.generation, ref.element_id)
                text = None  # the whole representation is this element's
                if ref.range is not None:
                    element = element_at(handle)
                    if element is None or (len(member.element_refs) > 1 and not _in_scope(element, part_scope, {})):
                        continue
                    text = element.text[ref.range.char_span.start:ref.range.char_span.end]
                parts.append((handle, ref, text))
            # the part holding more of the query's words stands first; otherwise reading order
            parts.sort(key=lambda part: -sum(word in (part[2] or "").casefold() for word in query_words))
            for handle, ref, text in parts:
                entry = candidates.setdefault(handle, {"ref": ref, "key": key, "score": score, "channels": set(),
                                                       "keys": [], "own": {}, "run": len(member.element_refs) > 1})
                entry["channels"].update(matched[key])
                entry["keys"].append(key)
                entry["own"][key] = texts[key] if text is None else text
        # An element holds the query's identifiers when any of its representations does (not only the best one).
        wanted = identifiers(request.query)
        ordered = prioritize_identifiers(
            list(candidates), lambda handle: "\n".join(texts[key] for key in candidates[handle]["keys"]),
            wanted)[:retrieval_top_n]
        elements = {handle: element_at(handle) for handle in ordered}
        ordered = [handle for handle in ordered if elements[handle] is not None]
        for handle in ordered:  # what of the element matched: its best representations, in rank order
            candidates[handle]["matched"] = "\n".join(
                candidates[handle]["own"][key] for key in candidates[handle]["keys"][:MATCHED_KEYS])
        retrieved = len(ordered)
        reranked_count, rerank_error = None, None
        if request.rerank and ordered:
            protected = [handle for handle in ordered
                         if _holds(wanted, [texts[key] for key in candidates[handle]["keys"]])]
            ordered, reranked_count, rerank_error, allowed = self._rerank(
                request, ordered, elements, candidates, rerank_top_n)
            # Identifier protection survives reranking: candidates holding the query's identifiers that are still
            # allowed stay first, whatever the reranker ranked or cut.
            first = [handle for handle in protected if handle in allowed]
            ordered = first + [handle for handle in ordered if handle not in first]
        # The result boundary (4.9): documents judged again with current values; when any is no longer allowed the
        # search runs again over the rest (results, counts and channel ranges then cover only allowed documents).
        current = self._current(request, targets)
        if len(current) < len(targets):
            # Documents left during the search: the candidates are chosen again from those still allowed (the
            # channels' cut was taken over the old scope, so filtering it would lose candidates of the rest).
            return self._ranked(request, snapshot, current, self._scope(request, current))
        # The reranking size limits the result only when reranking actually ran (5.5).
        result_limit = min(request.limit, rerank_top_n if reranked_count is not None else retrieval_top_n)
        hits = []
        for rank, handle in enumerate(ordered[:result_limit], 1):
            entry, element = candidates[handle], elements[handle]
            item = representations[entry["key"]]
            hits.append(SearchHit(
                element_ref=entry["ref"], representation_id=item.representation_id, representation_kind=item.kind,
                rank=rank, score=entry["score"],
                matched_channels=sorted({SearchChannel(channel) for channel in entry["channels"]}),
                excerpt=(entry.get("matched") or item.text)[:EXCERPT_CHARS * MATCHED_KEYS],
                generated=any(representations[key].kind in GENERATED_KINDS for key in entry["keys"][:MATCHED_KEYS]),
                source_locations=element.source_locations, provenance=element.provenance,
                quality_status=element.quality_status))
        return SearchResponse(
            mode="ranked", hits=Page(items=hits, continuation=Continuation(has_more=False, next_cursor=None),
                                     total_count=None),
            channels_used=executions,
            counts=SearchCounts(retrieved_count=retrieved, reranked_count=reranked_count, returned_count=len(hits)),
            **({"rerank_error": rerank_error} if rerank_error else {}))

    def _rerank(self, request: SearchRequest, ordered: list[tuple], elements: dict, candidates: dict,
                rerank_top_n: int) -> tuple[list[tuple], int | None, Error | None, set]:
        """The reranking model (1.10) over the candidates' own content (`rerank_text`), not their search
        representation, which may carry headings or captions of other elements. Skipped (no fitting model) or
        failed reranking keeps the candidates in their search order with `reranked_count = null`; a failure is
        returned as its error."""
        context = request.request_context
        # Right before the model call, every input document is judged again with current values (4.9; the gateway's
        # transfer policy does not replace it); a document no longer allowed gives nothing to the model or the result.
        allowed = [handle for handle in ordered if self._still_allowed(request, handle[0])]
        if not allowed:
            return [], None, None, set()
        from indexer.model_gateway import ModelCall, ModelError

        call = ModelCall(TaskType.RERANKING, context.data_policy,
                         tuple(sorted({handle[0] for handle in allowed})))
        try:
            decision = self.gateway.decide(call) if self.gateway is not None else None
        except ModelError:
            decision = None
        if decision is None:  # no reranking model fits the combined policy: skipped (5.5)
            return allowed, None, None, set(allowed)
        take = min(rerank_top_n, len(allowed))
        # the part of each candidate the search matched (a long element's start would hide a match deep inside)
        runs: dict[tuple, dict] = {}

        def content(handle: tuple) -> str:  # a part of a run is judged by the whole run's text
            if candidates[handle]["run"]:
                key = handle[:2]
                if key not in runs:
                    runs[key] = text_runs(self.models.list_relations(*key),
                                          lambda element_id: self.models.get_element(*key, element_id))
                if (run := runs[key].get(handle[2])) is not None:
                    return run.text
            return rerank_text(elements[handle])
        documents = [focused_excerpt(content(handle), representation=candidates[handle].get("matched"),
                                     limit=RERANK_CHARS) for handle in allowed]
        try:
            result = self.gateway.rerank(decision, call, request.query, documents, take).value
            chosen = []
            for index, score in result:
                chosen.append(allowed[index])
                candidates[allowed[index]]["rerank_score"] = score
        except Exception as error:  # noqa: BLE001 - the search results stay; the failure is reported (5.5)
            return allowed, None, error_of(error, "the reranking model failed"), set(allowed)
        for handle in chosen:
            candidates[handle]["score"] = candidates[handle].pop("rerank_score")
        return chosen, len(chosen), None, set(allowed)

    def _current(self, request: SearchRequest, targets: list[Target]) -> list[Target]:
        return [target for target in targets if self._still_allowed(request, target.document_id)]

    def _still_allowed(self, request: SearchRequest, document_id: str) -> bool:
        """The pre-filter of `_targets` on current values for one document (deletion, scope, approval, owner,
        parent; the requested scope on the snapshot's values is unchanged and not re-read)."""
        facts = self._facts(document_id)
        if facts is None:
            return False
        access_filter = build_access_filter(request.request_context, AccessFilterRequested(), ())
        return filter_allows(access_filter, facts, self._parent(facts), facts.document)

    # --- exact match ---------------------------------------------------------------------------------------------

    def _exact(self, request: SearchRequest, snapshot: ReadSnapshot, targets: list[Target],
               scope: Scope) -> SearchResponse:
        """Exact match over the source content of every element in scope (5.4): element text, grid table cells and
        dataset rows (never a representation or a generated text such as a dataset's column summary). Units whose
        content was not extracted completely are `unconfirmed_ranges` of a `partial` scope. Results are paged by
        the key of the last returned row, so a row leaving the scope never shifts the rows after it."""
        unit = request.result_unit or "element"
        conditions = request.exact_conditions
        binding = canonical_hash({"operation": EXACT_MATCH, "snapshot": snapshot.snapshot_id, "unit": unit,
                                  "conditions": [item.to_contract() for item in conditions],
                                  "filter": request.filter.to_contract() if request.filter else None,
                                  "kinds": [kind.value for kind in request.representation_kinds or ()],
                                  "requester": access_fingerprint(request.request_context)})
        try:
            after = decode_cursor(request.cursor, binding)
        except StoreError as error:
            raise SearchError(error.error) from error
        matched: list[tuple[Element, list[Occurrence], list[Element]]] = []
        gaps: list[SourceRange] = []
        for target in targets:
            found, missing = self._scan(target, scope, conditions)
            matched += found
            gaps += missing
        # The result boundary (4.9): documents judged again with current values before anything is counted or
        # returned; a document no longer allowed leaves the matches, the gaps and the scanned count.
        targets = self._current(request, targets)
        allowed = {target.document_id for target in targets}
        matched = [item for item in matched if item[0].document_id in allowed]
        gaps = [item for item in gaps if item.document_id in allowed]
        matched.sort(key=lambda item: _row_key(item[0], "element"))
        if unit == "document":
            firsts: dict[str, tuple] = {}
            for element, occurrences, reached in matched:
                firsts.setdefault(element.document_id, (element, occurrences, reached))
            rows = list(firsts.values())
        else:
            rows = matched
        last = tuple(json.loads(after)) if after is not None else None
        remaining = [row for row in rows if last is None or _row_key(row[0], unit) > last]
        page = remaining[:request.limit]
        has_more = len(remaining) > len(page)
        runs = {key: self._runs(*key) for key in {(item[0].document_id, item[0].generation) for item in page}}

        def excerpt(element: Element, reached: list[Element]) -> str:
            if not reached:
                return element.text[:EXCERPT_CHARS]
            run = runs[element.document_id, element.generation][element.element_id]  # a match going past the page
            before, after = run.around(element.element_id)
            start = len(before) + max(0, len(element.text) - EXCERPT_CHARS // 2)
            return run.text[start:len(run.text) - len(after) + EXCERPT_CHARS // 2]
        hits = [SearchHit(
            element_ref=element_ref(element), score=None, matched_channels=[SearchChannel.EXACT_MATCH],
            excerpt=excerpt(element, reached), generated=False,
            source_locations=[*element.source_locations,
                              *(location for part in reached for location in part.source_locations)],
            provenance=element.provenance, quality_status=element.quality_status,
            **({"occurrences": occurrences, "occurrence_count": len(occurrences)} if unit == "occurrence" else {}))
            for element, occurrences, reached in page]
        gap_documents = {item.document_id for item in gaps}
        ranges = _ranges(targets)
        completed = _ranges([target for target in targets if target.document_id not in gap_documents])
        completeness = (Completeness(state="complete", reasons=[]) if not gaps else Completeness(
            state="partial", reasons=[CoverageGapReason.UNPROCESSED], unconfirmed_ranges=gaps))
        coverage = ExactMatchCoverage(
            conditions=list(conditions), scanned_document_count=len(targets),
            matched_document_count=len({item[0].document_id for item in matched}),
            matched_element_count=len(matched),
            occurrence_count=sum(len(item[1]) for item in matched) if unit == "occurrence" else None,
            scope_completeness=completeness, exhausted=not has_more)
        outcome = "partial" if gaps else "ok" if matched else "empty"
        next_cursor = encode_cursor(json.dumps(list(_row_key(page[-1][0], unit))), binding) if has_more else None
        return SearchResponse(
            mode="exact_match",
            hits=Page(items=hits, continuation=Continuation(has_more=has_more, next_cursor=next_cursor),
                      total_count=len(rows)),
            channels_used=[ChannelExecution(channel=SearchChannel.EXACT_MATCH, outcome=outcome,
                                            target_ranges=ranges, completed_ranges=completed)],
            counts=SearchCounts(retrieved_count=len(rows), reranked_count=None, returned_count=len(hits)),
            exact_coverage=coverage)

    def _runs(self, document_id: DocumentId, generation: int) -> dict[str, TextRun]:
        return text_runs(self.models.list_relations(document_id, generation),
                         lambda element_id: self.models.get_element(document_id, generation, element_id))

    def _scan(self, target: Target, scope: Scope, conditions: Sequence[ExactMatchCondition]
              ) -> tuple[list[tuple[Element, list[Occurrence], list[Element]]], list[SourceRange]]:
        """Matched elements of one document generation and the source units it could not confirm."""
        elements = self._elements(target.document_id, target.generation)
        by_id = {element.element_id: element for element in elements}
        found: list[tuple[Element, list[Occurrence], list[Element]]] = []
        gaps: list[SourceRange] = []
        runs = text_runs(self.models.list_relations(target.document_id, target.generation), by_id.get)
        for element in elements:
            if not _in_scope(element, scope, by_id):
                continue
            extension = (_REGISTRY[ElementType.TABLE].extension(element)
                         if element.element_type == ElementType.TABLE else None)
            if extension is not None and extension.representation == "dataset":
                dataset = self.datasets.dataset(element) if self.datasets is not None else None
                if dataset is None:
                    gaps.append(SourceRange(document_id=element.document_id,
                                            source_unit_ids=[element.source_locations[0].source_unit_id]))
                    continue
                values = [value for condition in conditions for value in condition.values]
                try:
                    cells = self.datasets.candidates(element_ref(element), element, dataset, values)
                except Exception:  # noqa: BLE001 - too many candidates or a failed query: not concluded
                    log_event(LOG, "exact match on a dataset not concluded", logging.WARNING,
                              dataset_id=dataset.dataset_id)
                    gaps.append(SourceRange(document_id=element.document_id,
                                            source_unit_ids=[element.source_locations[0].source_unit_id]))
                    continue
                occurrences = dataset_occurrences(element, cells, conditions)
            else:
                run = runs.get(element.element_id)
                admitted = {part.element_id for part in (run.parts if run else ()) if _in_scope(part, scope, by_id)}
                occurrences, reached = occurrences_in_run(element, conditions, run, admitted)
                if occurrences:
                    found.append((element, occurrences, reached))
                continue
            if occurrences:
                found.append((element, occurrences, []))
        return found, gaps + self._unextracted(target, scope)

    def _unextracted(self, target: Target, scope: Scope) -> list[SourceRange]:
        """Source units that may hold text the scan could not read: an evidence kind that can carry a searched value
        (`TEXT_EVIDENCE`) is not extracted completely there (3.5 coverage; `may_contain = unknown` stays unconfirmed,
        never `no` because nothing was detected). An exact match cannot confirm an absence in those units."""
        units = {unit.source_unit_id: unit for unit in self.models.list_source_units(target.document_id,
                                                                                       target.generation)}
        gaps = []
        for unit_id, items in sorted(self.models.get_evidence_coverage(target.document_id, target.generation).items()):
            unit = units.get(unit_id)
            if scope.page_range is not None and unit is not None and unit.unit_kind == SourceUnitKind.PAGE and not (
                    scope.page_range[0] <= unit.ordinal <= scope.page_range[1]):
                continue
            if any(item.evidence_kind in TEXT_EVIDENCE and item.may_contain != "no"
                   and item.extracted.state != "complete" for item in items):
                gaps.append(SourceRange(document_id=target.document_id, source_unit_ids=[unit_id]))
        return gaps


def _holds(wanted: Sequence[str], texts: Sequence[str]) -> bool:
    return bool(wanted) and bool(set(wanted) & {found for text in texts for found in identifiers(text)})


def _ranges(targets: Sequence[Target]) -> list[SourceRange]:
    return [SourceRange(document_id=target.document_id) for target in targets]


def _first_page(element: Element) -> int:
    return min((location.page_number for location in element.source_locations if location.page_number), default=0)


def _row_key(element: Element, unit: str) -> tuple:
    """The stable order key of a result row (the cursor holds the last returned one)."""
    if unit == "document":
        return (element.document_id,)
    return element.document_id, _first_page(element), element.element_id


def _in_scope(element: Element, scope: Scope, by_id: dict[str, Element]) -> bool:
    """The element conditions of the scope on the element itself (the representation rules of 5.1: page furniture
    is never content, a table of contents only with `include_excluded`; representation kinds do not apply)."""
    if element.purpose == ElementPurpose.NOTICE or element.text_role in NOT_REPRESENTED_ROLES:
        return False
    if element.text_role in NOT_FACT_ROLES and not scope.include_excluded:
        return False
    if scope.element_types is not None and str(element.element_type) not in scope.element_types:
        return False
    if scope.quality_statuses is not None and str(element.quality_status) not in scope.quality_statuses:
        return False
    if scope.page_range is not None:
        start, end = scope.page_range
        if not any(location.page_number is not None and start <= location.page_number <= end
                   for location in element.source_locations):
            return False
    if scope.section_element_ids is not None:
        sections, current = set(scope.section_element_ids), element
        while current is not None and current.element_id not in sections:
            current = by_id.get(current.parent_element_id) if current.parent_element_id else None
        return current is not None
    return True


# --- exact-match occurrences (5.4) ---------------------------------------------------------------------------


def _starter(char: str) -> bool:
    """A character that starts a canonical segment (it never composes with the character before it)."""
    code = ord(char)
    return unicodedata.combining(char) == 0 and not (0x1161 <= code <= 0x1175 or 0x11A8 <= code <= 0x11C2)


def normalized(text: str, normalization: Sequence[Normalization]) -> tuple[str, list[tuple[int, int]]]:
    """The normalized text and, for each of its characters, the source characters `[start, end)` it comes from.

    Normalization runs per canonical segment (a starter and the marks or Hangul vowel/final jamo that compose
    with it), so decomposed text composes as a whole string would, and every output character maps back to the
    whole segment it came from."""
    names = set(normalization)
    output: list[str] = []
    origin: list[tuple[int, int]] = []
    bounds = [index for index, char in enumerate(text) if index == 0 or _starter(char)] + [len(text)]
    for start, end in pairwise(bounds):
        piece = text[start:end]
        if Normalization.UNICODE_NFC in names:
            piece = unicodedata.normalize("NFC", piece)
        if Normalization.WIDTH_FOLD in names:
            piece = unicodedata.normalize("NFKC", piece)
        if Normalization.CASE_FOLD in names:
            piece = piece.casefold()
        if Normalization.PUNCTUATION_STRIP in names:
            piece = "".join(c for c in piece if not unicodedata.category(c).startswith("P"))
        for c in piece:
            if Normalization.WHITESPACE_COLLAPSE in names and c.isspace():
                if output and output[-1] == " ":
                    origin[-1] = (origin[-1][0], end)
                    continue
                c = " "
            output.append(c)
            origin.append((start, end))
    return "".join(output), origin


def _spans(text: str, value: str, condition: ExactMatchCondition) -> list[tuple[int, int]]:
    norm, origin = normalized(text, condition.normalization)
    wanted, _ = normalized(value, condition.normalization)
    wanted = wanted.strip()
    if not wanted or not norm:
        return []
    found: list[tuple[int, int]] = []
    if condition.match == "exact" and condition.target == "identifier":
        # An explicitly given identifier of any shape (ABC-123, ABC123, 20260001, …), compared only under the
        # requested normalization, as a whole token: not inside a longer identifier (letters, digits, or a
        # connector followed by more of them). The ranking's identifier guess (`lexical_rules`) is not used.
        position = norm.find(wanted)
        while position >= 0:
            end = position + len(wanted)
            if _token_edge(norm, position - 1, -1) and _token_edge(norm, end, 1):
                found.append((position, end))
            position = norm.find(wanted, position + 1)
    elif condition.match == "exact":
        stripped = norm.strip()
        if stripped == wanted:
            offset = norm.index(stripped)
            found.append((offset, offset + len(stripped)))
    else:
        position = norm.find(wanted)
        while position >= 0:
            end = position + len(wanted)
            if condition.match == "substring" or (
                    (position == 0 or not norm[position - 1].isalnum()) and (end == len(norm) or not norm[end].isalnum())):
                found.append((position, end))
                position = norm.find(wanted, end)
            else:
                position = norm.find(wanted, position + 1)
    return [(origin[start][0], origin[end - 1][1]) for start, end in found]


_CONNECTORS = frozenset("-._/")


def _token_edge(text: str, index: int, step: int) -> bool:
    """Whether `text[index]` (the character just outside a match, looking away by `step`) ends the token."""
    if index < 0 or index >= len(text):
        return True
    char = text[index]
    if char.isalnum():
        return False
    beyond = index + step
    return not (char in _CONNECTORS and 0 <= beyond < len(text) and text[beyond].isalnum())


def matched_spans(text: str, conditions: Sequence[ExactMatchCondition]) -> list[tuple[int, int]]:
    """The spans of `text` an exact match finds (the search rule of 5.4), for callers outside the search."""
    return _all_spans(text, conditions)


def _all_spans(text: str, conditions: Sequence[ExactMatchCondition]) -> list[tuple[int, int]]:
    """Distinct source spans matching any value of any condition (not `expansion_values`, 5.3): one place in
    the source is one occurrence however many values or conditions match it."""
    spans = {span for condition in conditions for value in condition.values for span in _spans(text, value, condition)}
    return sorted(spans)


_REGISTRY = default_registry()


def occurrences_in(element: Element, conditions: Sequence[ExactMatchCondition]) -> list[Occurrence]:
    """Occurrences in each cell of a grid table, otherwise in the element text — a table's serialized text is
    never counted besides its cells."""
    location = element.source_locations[0]
    extension = _grid(element)
    if extension is not None:
        return [_cell_occurrence(location, cell.row, cell.col, cell.row + cell.row_span - 1,
                                 cell.col + cell.col_span - 1)
                for cell in extension.cells for _ in _all_spans(cell.value.raw or "", conditions)]
    return [Occurrence(char_span=CharSpan(start=start, end=end), source_location=location,
                       element_range=ElementRange(kind="char_span", char_span=CharSpan(start=start, end=end)))
            for start, end in _all_spans(element.text, conditions)]


def occurrences_in_run(element: Element, conditions: Sequence[ExactMatchCondition], run: TextRun | None,
                       admitted: set[str]) -> tuple[list[Occurrence], list[Element]]:
    """`occurrences_in` for an element that may be a part of a run (3.16 `continues`): matched with the run's text
    around it, so a value split by a page break is found and half of it is not taken for a whole one. A match
    belongs to the element it starts in (`char_span`: its share there) and counts only when every part it reaches is
    `admitted`. Returns the occurrences and the later parts they reach."""
    if run is None or _grid(element) is not None:
        return occurrences_in(element, conditions), []
    before, after = run.around(element.element_id)
    location, length = element.source_locations[0], len(element.text)
    index, later, offset = run.position(element.element_id), [], length
    for between, part in zip(run.between[index:], run.parts[index + 1:], strict=True):
        offset += len(between)
        later.append((offset, part))
        offset += len(part.text)
    found, reached = [], {}
    for first, last in _all_spans(before + element.text + after, conditions):
        start, end = first - len(before), last - len(before)
        if not 0 <= start < length:
            continue
        touched = [part for at, part in later if at < end]
        if any(part.element_id not in admitted for part in touched):
            continue
        reached |= {part.element_id: part for part in touched}
        span = CharSpan(start=start, end=min(end, length))
        found.append(Occurrence(char_span=span, source_location=location,
                                element_range=ElementRange(kind="char_span", char_span=span)))
    return found, list(reached.values())


def dataset_occurrences(element: Element, cells: dict[tuple[int, int], str],
                        conditions: Sequence[ExactMatchCondition]) -> list[Occurrence]:
    """Occurrences in a dataset table, on its source cells only: the header cells the element keeps and the
    candidate cells of its cells layer (`DatasetAccess.candidates`), each confirmed by the exact-match rule.
    Positions are table coordinates (`CellRange`, row 0 = the table's first row); in a sheet each occurrence's
    `source_location` names the sheet cell. Generated texts (the column summary) are not source content."""
    location = element.source_locations[0]
    origin = table_origin(location.a1_range) if location.a1_range else None
    extension = _REGISTRY[ElementType.TABLE].extension(element)
    found = []
    for cell in (extension.cells if extension else ()):
        if cell.is_header:
            a1 = f"{get_column_letter(origin[1] + cell.col)}{origin[0] + cell.row}" if origin else None
            found += [_cell_occurrence(location, cell.row, cell.col, cell.row + cell.row_span - 1,
                                       cell.col + cell.col_span - 1, a1=a1)
                      for _ in _all_spans(cell.value.raw or "", conditions)]
    headers = {(cell.row, cell.col) for cell in (extension.cells if extension else ()) if cell.is_header}
    for (row, col), text in sorted(cells.items()):
        if (row, col) in headers:
            continue
        a1 = f"{get_column_letter(origin[1] + col)}{origin[0] + row}" if origin else None
        found += [_cell_occurrence(location, row, col, row, col, a1=a1) for _ in _all_spans(text, conditions)]
    return found


def _cell_occurrence(location, start_row: int, start_col: int, end_row: int, end_col: int, *,
                     a1: str | None = None) -> Occurrence:
    if a1 is not None:  # the occurrence's own sheet cell
        location = location.model_copy(update={"a1_range": a1})
    return Occurrence(source_location=location, element_range=ElementRange(kind="cell_range", cell_range=CellRange(
        start_row=start_row, start_col=start_col, end_row=end_row, end_col=end_col)))


def _grid(element: Element):
    """The table extension of a grid table with cells (a dataset table's cells are its header only)."""
    extension = _REGISTRY[ElementType.TABLE].extension(element) if element.element_type == ElementType.TABLE else None
    return extension if extension is not None and extension.cells and extension.representation == "grid" else None


def rerank_text(element: Element) -> str:
    """The content the reranker may see: the element's own content — the cell values of a grid table, otherwise the
    element text."""
    extension = _grid(element)
    if extension is not None:
        rows: dict[int, list[str]] = {}
        for cell in sorted(extension.cells, key=lambda cell: (cell.row, cell.col)):
            rows.setdefault(cell.row, []).append(cell.value.raw or "")
        return "\n".join(" | ".join(values) for values in rows.values())
    return element.text


_EXCERPT_SPACE = re.compile(r"\s+")


def _fold(text: str) -> str:
    return _EXCERPT_SPACE.sub(" ", unicodedata.normalize("NFKC", text or "")).strip().casefold()


def focused_excerpt(text: str, *, representation: str | None = None, values: Sequence[str] = (),
                    limit: int = EXCERPT_CHARS) -> str:
    """The excerpt of a hit (and what the reranker reads): the element's own checked text, cut to where the search
    matched.

    A text within `limit` is given whole. Otherwise its lines are chosen where the match is: lines with at least
    half of their cells (` | ` parts of a table row) in the matched representations (a ranked hit's row groups or
    chunks; a long row's pieces each hold part of it), or lines holding a searched value (an exact match). A table
    keeps its first line (the header) ahead of them; parts left out are marked `…`. Without a located match the
    excerpt is the text's beginning. The excerpt is never other text than the element's."""
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    matched = _fold(representation or "")
    wanted = [_fold(value) for value in values if _fold(value)]

    def located(line: str) -> bool:
        folded = _fold(line)
        if not folded:
            return False
        if wanted and any(value in folded for value in wanted):
            return True
        if matched:
            cells = [_fold(cell) for cell in line.split(" | ")]
            cells = [cell for cell in cells if cell]
            # at least half of its cells: a long row's pieces each hold part of it
            return bool(cells) and 2 * sum(1 for cell in cells if cell in matched) >= len(cells)
        return False

    chosen = [index for index, line in enumerate(lines) if index and located(line)]
    if not chosen:
        anchor = _anchor(text, representation or "")
        if anchor is not None:  # a chunk is a slice of the text: start a little before where it is
            start = max(0, anchor - limit // 4)
            return text[start:start + limit]
        return _best_window(text, matched, wanted, limit)
    keep = [0, *chosen] if " | " in lines[0] else chosen
    parts, used, last = [], 0, None
    for index in keep:
        line = lines[index]
        piece = (line if last is None or index == last + 1 else "…\n" + line)
        if used + len(piece) + 1 > limit:
            break
        parts.append(piece)
        used += len(piece) + 1
        last = index
    return "\n".join(parts) or text[:limit]


_WORD = re.compile(r"\w{2,}")
_PROBE = 40


def _anchor(text: str, representation: str) -> int | None:
    """Where the matched representations' text lies in the element text (its first piece found, in rank order)."""
    for part in representation.split("\n"):
        part = part.strip()
        if len(part) < _PROBE:
            continue
        for probe in (part[:_PROBE], part[-_PROBE:], part[len(part) // 2 - _PROBE // 2:len(part) // 2 + _PROBE // 2]):
            position = text.find(probe)
            if position >= 0:
                return position
    return None


def _best_window(text: str, matched: str, wanted: list[str], limit: int) -> str:
    """A long text without located lines (one long paragraph): the `limit`-sized window holding a searched value,
    or sharing the most words with the matched representations; the start when neither locates anything."""
    windows = [text[start:end] for _, start, end in split_text_ranges(text, chars=limit)]
    if wanted:
        found = next((window for window in windows if any(value in _fold(window) for value in wanted)), None)
        if found is not None:
            return found
    words = set(_WORD.findall(matched))
    if not words or len(windows) < 2:
        return text[:limit]
    present = [words & set(_WORD.findall(_fold(window))) for window in windows]
    spread = {word: sum(1 for found in present if word in found) for word in words}
    # a word found in every window says nothing about where the match is: rarer words weigh more
    scores = [sum(1 / spread[word] for word in found) for found in present]
    best = max(range(len(windows)), key=lambda index: (scores[index], -index))
    return windows[best] if scores[best] else text[:limit]
