"""Search service (contract 5.3–5.5, 4.4; plans P-09, P-12, P-14, P-15). Internal: the `search` tool (6.3) of
the next stage calls it; there is no standalone search endpoint (10.2).

Read snapshots (`capture_snapshot`): the documents the requester can access when the run starts (`access.can_access`)
are the fixed upper bound; the store pins each one's active publication and scope values in one transaction, and
the embedding spaces come from the question's (or the default) embedding models with their query encoders.

Every search, before any channel runs (4.9 사전 필터):
1. the snapshot's documents are re-judged with current values through the request's `AccessFilter`
   (`access.filter_allows`: deletion, front-end scope, approval, owner, parent, excluded ids — current; the
   requested scope on snapshot-time values) and the document part of `SearchFilter` (snapshot-time collection,
   tags, validity; default validity `effective` and `unknown`, implementation decision: no revision lineage
   exists yet, so `unknown` documents have no other valid version);
2. the remaining documents give the `Scope`: their visible publications plus the representation conditions;
3. every channel generates candidates inside that scope only — the lexical engine joins it in its queries, the
   vector index filters by it inside Qdrant. Access attributes are not copied into index payloads, so a
   deletion, approval change or access-tag change blocks the document on the very next call (no reflection lag,
   `excluded_document_ids` only carries the run's own exclusions). Counts are taken from these candidates only.

Ranked (`mode = ranked`, 5.5): lexical once + dense once per distinct `embedding_contract` with the snapshot's
query encoder (version-pinned), fused by rank (RRF k=60) and grouped by element; candidates holding the query's
identifiers come first; optional reranking runs only on candidates whose content passed the pre-provision check
(`security.ensure_assessed`), and is skipped (`reranked_count = null`) when no reranking model fits the policy.
A failing space or channel is reported in `channels_used` and makes the outcome partial, never empty.

Exact match (`mode = exact_match`, 5.4): every representation in scope whose letters-and-digits skeleton holds the
value (identifiers: also equal canonical identifier) is a candidate — no ranking, no truncation; occurrences are
counted on the document model (element text, or table cells for grid tables, never both), results are paged by a
cursor bound to the snapshot, the conditions, the result unit and the requester.
"""
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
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
from indexer.contract.capabilities import RepresentationKind, SearchChannel
from indexer.contract.common import (
    DocumentId,
    ModelId,
    Permission,
    PublicationId,
    RequestContext,
    access_fingerprint,
)
from indexer.contract.documents import DocumentFormat, Validity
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
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import (
    CellRange,
    CharSpan,
    Completeness,
    Continuation,
    ElementRange,
    ElementRef,
    Page,
    SourceRange,
)
from indexer.element_types import default_registry
from indexer.element_types.bundle import element_ref
from indexer.search.fusion import (
    DEFAULT_RERANK_TOP_N,
    DEFAULT_RETRIEVAL_TOP_N,
    XLSX_RERANK_TOP_N,
    XLSX_RETRIEVAL_TOP_N,
    reciprocal_rank_fusion,
)
from indexer.search.indexing import SearchIndexes
from indexer.search.lexical_rules import (
    IDENTIFIER,
    canonical_identifier,
    identifiers,
    lexical_search,
    prioritize_identifiers,
    skeleton,
)
from indexer.search.scope import Scope
from indexer.security import assessment_value, make_item
from indexer.store.base import decode_cursor, encode_cursor, utc_now
from indexer.store.documents.interface import DocumentStore
from indexer.store.errors import StoreError
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore, SnapshotDocument

FACT_KINDS = tuple(kind.value for kind in RepresentationKind)
DEFAULT_VALIDITY = (Validity.EFFECTIVE, Validity.UNKNOWN)
EXCERPT_CHARS = 600
EXACT_MATCH = "search.exact_match"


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
    security: Any = None  # security.SecurityService (pre-provision checks before reranking)
    clock: Callable[[], datetime] = utc_now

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
        spaces: dict[str, EmbeddingSpace] = {}
        for decision in decisions:
            info = self.gateway.embedding_space(decision)
            spaces.setdefault(info.embedding_contract, EmbeddingSpace(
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
        return self.publication.capture_snapshot(context, spaces, ids, expires_at)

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
            section_element_ids=tuple(sorted(sections)) if sections is not None else None)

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

    def search(self, request: SearchRequest, *, run_id: str | None = None) -> SearchResponse:
        """`run_id`: the run the search belongs to; query-time assessments before reranking are recorded under it
        (3.13). Without it reranking is skipped, so no unassessed content reaches a model."""
        snapshot = self._snapshot(request)
        targets = self._targets(snapshot, request)
        scope = self._scope(request, targets)
        if request.mode == "ranked":
            return self._ranked(request, snapshot, targets, scope, run_id)
        return self._exact(request, snapshot, targets, scope)

    # --- ranked ------------------------------------------------------------------------------------------------

    def _limits(self, request: SearchRequest, targets: list[Target]) -> tuple[int, int]:
        ids = request.filter.document_ids if request.filter else None
        if ids and len(ids) == 1 and len(targets) == 1 and targets[0].format == DocumentFormat.XLSX:
            return XLSX_RETRIEVAL_TOP_N, XLSX_RERANK_TOP_N
        return DEFAULT_RETRIEVAL_TOP_N, DEFAULT_RERANK_TOP_N

    def _query_vector(self, space: EmbeddingSpace, request: SearchRequest) -> list[float]:
        from indexer.model_gateway import ModelCall

        call = ModelCall(TaskType.EMBEDDING, request.request_context.data_policy)
        decision = self.gateway.pinned(call, space.query_model, space.query_connection_version,
                                       space.embedding_contract)
        return self.gateway.run(decision, call, lambda adapter: adapter.embed([request.query], query=True)).value[0]

    def _ranked(self, request: SearchRequest, snapshot: ReadSnapshot, targets: list[Target],
                scope: Scope, run_id: str | None) -> SearchResponse:
        retrieval_top_n, rerank_top_n = self._limits(request, targets)
        channels = set(request.channels or (SearchChannel.LEXICAL, SearchChannel.DENSE))
        ranges = [SourceRange(document_id=target.document_id) for target in targets]
        executions: list[ChannelExecution] = []
        rankings: dict[str, list[str]] = {}
        texts: dict[str, str] = {}

        def record(channel, key, outcome, error=None, contract=None):
            executions.append(ChannelExecution(
                channel=channel, embedding_contract=contract, outcome=outcome, target_ranges=ranges,
                completed_ranges=ranges if outcome in ("ok", "empty") else [], **({"error": error} if error else {})))

        if SearchChannel.LEXICAL in channels:
            if not targets:
                record(SearchChannel.LEXICAL, "lexical", "empty")
            else:
                try:
                    hits = lexical_search(self.indexes.lexical.scoped(scope), request.query, retrieval_top_n)
                except Exception:  # noqa: BLE001 - an index failure is the channel's error, not an empty result (5.5)
                    record(SearchChannel.LEXICAL, "lexical", "error",
                           make_error("DEPENDENCY_UNAVAILABLE", "the lexical index failed"))
                else:
                    rankings["lexical"] = [key for key, _, _ in hits]
                    texts.update({key: text for key, _, text in hits})
                    record(SearchChannel.LEXICAL, "lexical", "ok" if hits else "empty")
        if SearchChannel.DENSE in channels:
            wanted = set(request.embedding_model_ids or ())
            spaces = [space for space in snapshot.embedding_spaces
                      if not wanted or space.embedding_model_id in wanted]
            if wanted - {space.embedding_model_id for space in snapshot.embedding_spaces}:
                raise _fail("INVALID_REQUEST", "embedding models must be among the snapshot's spaces (5.3)")
            done = set()
            for space in spaces:
                if space.embedding_contract in done:
                    continue  # the same space under another model id is searched once (5.5)
                done.add(space.embedding_contract)
                if not targets:
                    record(SearchChannel.DENSE, space.embedding_contract, "empty", contract=space.embedding_contract)
                    continue
                try:
                    vector = self._query_vector(space, request)
                    ids = self.indexes.lexical.scoped(scope).members() if scope.needs_membership_ids else None
                    hits = self.indexes.vectors.search(space.embedding_contract, vector, scope, retrieval_top_n, ids)
                except Exception as error:  # noqa: BLE001 - one space's failure stays in that space (5.5)
                    found = getattr(error, "error", None)
                    record(SearchChannel.DENSE, space.embedding_contract, "error",
                           found if isinstance(found, Error) else make_error(
                               "DEPENDENCY_UNAVAILABLE", "the embedding space could not be searched"),
                           contract=space.embedding_contract)
                    continue
                rankings[f"dense:{space.embedding_contract}"] = [key for key, _ in hits]
                record(SearchChannel.DENSE, space.embedding_contract, "ok" if hits else "empty",
                       contract=space.embedding_contract)
        for channel in channels - {SearchChannel.LEXICAL, SearchChannel.DENSE}:
            record(channel, channel.value, "not_applicable")

        fused = reciprocal_rank_fusion(list(rankings.values()), retrieval_top_n) if rankings else []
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
        for key, score in fused:
            item = representations.get(key)
            member = memberships.get((by_publication.get(item.document_id), key)) if item else None
            if member is None:
                continue
            ref = member.element_refs[0]
            handle = (ref.document_id, ref.generation, ref.element_id)
            entry = candidates.setdefault(handle, {"ref": ref, "key": key, "score": score, "channels": set()})
            entry["channels"].update(matched[key])
        ordered = prioritize_identifiers(list(candidates), lambda handle: texts[candidates[handle]["key"]],
                                         identifiers(request.query))
        elements = {handle: self.models.get_element(*handle) for handle in ordered}
        ordered = [handle for handle in ordered if elements[handle] is not None]
        retrieved = len(ordered)
        reranked_count = None
        if request.rerank and ordered:
            ordered, reranked_count = self._rerank(request, ordered, elements, texts, candidates, rerank_top_n,
                                                   run_id)
        result_limit = min(request.limit, rerank_top_n if request.rerank else retrieval_top_n)
        hits = []
        for rank, handle in enumerate(ordered[:result_limit], 1):
            entry, element = candidates[handle], elements[handle]
            item = representations[entry["key"]]
            hits.append(SearchHit(
                element_ref=entry["ref"], representation_id=item.representation_id, representation_kind=item.kind,
                rank=rank, score=entry["score"],
                matched_channels=sorted({SearchChannel(channel) for channel in entry["channels"]}),
                excerpt=item.text[:EXCERPT_CHARS], generated=False, source_locations=element.source_locations,
                provenance=element.provenance, quality_status=element.quality_status))
        return SearchResponse(
            mode="ranked", hits=Page(items=hits, continuation=Continuation(has_more=False, next_cursor=None),
                                     total_count=None),
            channels_used=executions,
            counts=SearchCounts(retrieved_count=retrieved, reranked_count=reranked_count, returned_count=len(hits)))

    def _rerank(self, request: SearchRequest, ordered: list[tuple], elements: dict, texts: dict, candidates: dict,
                rerank_top_n: int, run_id: str | None) -> tuple[list[tuple], int | None]:
        """Pre-provision check (3.13, F-10) of every candidate, then the reranking model (1.10)."""
        if self.security is None or run_id is None:
            return ordered, None
        context = request.request_context
        allowed, withheld = [], set()
        by_document: dict[str, list[tuple]] = {}
        for handle in ordered:
            by_document.setdefault(handle[0], []).append(handle)
        for document_id, handles in by_document.items():
            items = [assessment_item(elements[handle]) for handle in handles]
            check = self.security.ensure_assessed(document_id, items, "query", context,
                                                  generation=handles[0][1], run_id=run_id)
            for handle, status in zip(handles, check.statuses, strict=True):
                if status != "provisionable":
                    withheld.add(handle)
        allowed = [handle for handle in ordered if handle not in withheld]
        if not allowed:
            return [], None
        from indexer.model_gateway import ModelCall, ModelError

        call = ModelCall(TaskType.RERANKING, context.data_policy,
                         tuple(sorted({handle[0] for handle in allowed})))
        try:
            decision = self.gateway.decide(call) if self.gateway is not None else None
        except ModelError:
            decision = None
        if decision is None:
            return allowed, None  # no reranking model fits the combined policy: skipped (5.5)
        take = min(rerank_top_n, len(allowed))
        documents = [texts[candidates[handle]["key"]] for handle in allowed]
        result = self.gateway.run(decision, call, lambda adapter: adapter.rerank(request.query, documents, take)).value
        chosen = []
        for index, score in result[:take]:
            if not 0 <= index < len(allowed) or allowed[index] in chosen:
                raise _fail("DEPENDENCY_UNAVAILABLE", "the reranker returned an invalid candidate")
            candidates[allowed[index]]["score"] = score
            chosen.append(allowed[index])
        return chosen, len(chosen)

    # --- exact match ---------------------------------------------------------------------------------------------

    def _exact(self, request: SearchRequest, snapshot: ReadSnapshot, targets: list[Target],
               scope: Scope) -> SearchResponse:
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
        start = int(after) if after is not None else 0
        by_publication = {target.document_id: target.publication_id for target in targets}
        scoped = self.indexes.lexical.scoped(scope) if targets else None
        keys: set[str] = set()
        for condition in conditions:
            for value in condition.values:
                if scoped is None:
                    break
                exact_id = (canonical_identifier(value) if condition.target == "identifier"
                            and condition.match == "exact" else None)
                keys.update(scoped.scan(skeleton(value) or None, exact_id))
        representations = self.publication.get_representations(keys)
        memberships = self.publication.memberships_of(
            [(by_publication[item.document_id], key) for key, item in representations.items()
             if item.document_id in by_publication])
        refs: dict[tuple, ElementRef] = {}
        for member in memberships.values():
            for ref in member.element_refs:
                refs.setdefault((ref.document_id, ref.generation, ref.element_id), ref)
        matched: list[tuple[Element, list[Occurrence]]] = []
        for handle in sorted(refs):
            element = self.models.get_element(*handle)
            if element is None:
                continue
            occurrences = [occurrence for condition in conditions for occurrence in occurrences_of(element, condition)]
            if occurrences:
                matched.append((element, occurrences))
        matched.sort(key=lambda item: (item[0].document_id, _first_page(item[0]), item[0].element_id))
        if unit == "document":
            firsts: dict[str, tuple] = {}
            for element, occurrences in matched:
                firsts.setdefault(element.document_id, (element, occurrences))
            rows = list(firsts.values())
        else:
            rows = matched
        page = rows[start:start + request.limit]
        has_more = start + len(page) < len(rows)
        hits = [SearchHit(
            element_ref=element_ref(element), score=None, matched_channels=[SearchChannel.EXACT_MATCH],
            excerpt=element.text[:EXCERPT_CHARS], generated=False, source_locations=element.source_locations,
            provenance=element.provenance, quality_status=element.quality_status,
            **({"occurrences": occurrences, "occurrence_count": len(occurrences)} if unit == "occurrence" else {}))
            for element, occurrences in page]
        ranges = [SourceRange(document_id=target.document_id) for target in targets]
        coverage = ExactMatchCoverage(
            conditions=list(conditions), scanned_document_count=len(targets),
            matched_document_count=len({element.document_id for element, _ in matched}),
            matched_element_count=len(matched),
            occurrence_count=sum(len(occurrences) for _, occurrences in matched) if unit == "occurrence" else None,
            scope_completeness=Completeness(state="complete", reasons=[]), exhausted=not has_more)
        return SearchResponse(
            mode="exact_match",
            hits=Page(items=hits, continuation=Continuation(
                has_more=has_more, next_cursor=encode_cursor(str(start + len(page)), binding) if has_more else None),
                total_count=len(rows)),
            channels_used=[ChannelExecution(channel=SearchChannel.EXACT_MATCH, outcome="ok" if matched else "empty",
                                            target_ranges=ranges, completed_ranges=ranges)],
            counts=SearchCounts(retrieved_count=len(rows), reranked_count=None, returned_count=len(hits)),
            exact_coverage=coverage)


def _first_page(element: Element) -> int:
    return min((location.page_number for location in element.source_locations if location.page_number), default=0)


# --- exact-match occurrences (5.4) ---------------------------------------------------------------------------


def normalized(text: str, normalization: Sequence[Normalization]) -> tuple[str, list[int]]:
    """The normalized text and, for each of its characters, the index of the source character."""
    names = set(normalization)
    output: list[str] = []
    origin: list[int] = []
    for index, char in enumerate(text):
        piece = char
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
                    continue
                c = " "
            output.append(c)
            origin.append(index)
    return "".join(output), origin


def _spans(text: str, value: str, condition: ExactMatchCondition) -> list[tuple[int, int]]:
    norm, origin = normalized(text, condition.normalization)
    wanted, _ = normalized(value, condition.normalization)
    wanted = wanted.strip()
    if not wanted or not norm:
        return []
    found: list[tuple[int, int]] = []
    if condition.match == "exact" and condition.target == "identifier":
        target = canonical_identifier(value)
        for match in IDENTIFIER.finditer(norm):
            if canonical_identifier(match.group()) == target:
                found.append((match.start(), match.end()))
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
    return [(origin[start], origin[end - 1] + 1) for start, end in found]


_REGISTRY = default_registry()


def occurrences_of(element: Element, condition: ExactMatchCondition) -> list[Occurrence]:
    """Occurrences of the condition's values (not its `expansion_values`, 5.3) in the element: in each cell of a
    grid table, otherwise in the element text — a table's serialized text is never counted besides its cells."""
    location = element.source_locations[0]
    occurrences: list[Occurrence] = []
    extension = _REGISTRY[ElementType.TABLE].extension(element) if element.element_type == ElementType.TABLE else None
    if extension is not None and extension.cells:
        for cell in extension.cells:
            for value in condition.values:
                for _ in _spans(cell.value.raw or "", value, condition):
                    occurrences.append(Occurrence(source_location=location, element_range=ElementRange(
                        kind="cell_range", cell_range=CellRange(
                            start_row=cell.row, start_col=cell.col, end_row=cell.row + cell.row_span - 1,
                            end_col=cell.col + cell.col_span - 1))))
        return occurrences
    for value in condition.values:
        for start, end in _spans(element.text, value, condition):
            occurrences.append(Occurrence(char_span=CharSpan(start=start, end=end), source_location=location,
                                          element_range=ElementRange(kind="char_span",
                                                                     char_span=CharSpan(start=start, end=end))))
    occurrences.sort(key=lambda item: item.char_span.start if item.char_span else 0)
    return occurrences


def assessment_item(element: Element):
    """The pre-provision check item of a search candidate (security.items rule: body text, table cell values)."""
    location = element.source_locations[0]
    source_range = SourceRange(document_id=element.document_id, source_unit_ids=[location.source_unit_id],
                               source_locations=[location])
    extension = _REGISTRY[ElementType.TABLE].extension(element) if element.element_type == ElementType.TABLE else None
    if extension is not None and extension.cells:
        cells = [(f"{cell.row},{cell.col}", cell.value.raw or "") for cell in extension.cells]
        return make_item(source_range, EvidenceKind.TABLE_VALUE, assessment_value(EvidenceKind.TABLE_VALUE,
                                                                                    cells=cells))
    return make_item(source_range, EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text=element.text))

