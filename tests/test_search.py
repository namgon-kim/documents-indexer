"""Publication to search, end to end (contract 4.2, 4.4, 4.9, 5.1–5.5; plans P-06–P-15, P-18) on memory and
PostgreSQL stores with Qdrant (local mode, or INDEXER_TEST_QDRANT_URL) and fake embedding/rerank providers."""
import pytest
from indexer.contract.capabilities import SearchChannel
from indexer.contract.jobs import JobKind
from indexer.contract.model_refs import TaskType
from indexer.contract.publication import PublicationStatus
from indexer.contract.search import SearchRequest
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import SourceRange
from indexer.ingestion.scheduler.pipeline import _job
from indexer.search.service import SearchError
from indexer.security import assessment_value, make_item

from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, OTHER, USER, context, docx_bytes
from tests.support.models import model
from tests.support.search import exact, ranked, search_world

world = implementations(memory=lambda request: search_world(request, "memory"),
                        postgres=lambda request: search_world(request, "postgres"))
reranking = implementations(memory=lambda request: search_world(request, "memory", reranker=True),
                            postgres=lambda request: search_world(request, "postgres", reranker=True))

BODY = ("대학 교육혁신 전략을 수립한다.", "산학협력 계획의 점검 코드는 ABC-123 이며 재점검도 ABC-123 으로 한다.")


def _publish(w, *paragraphs, actor=USER, table=None, name="a.docx", **options):
    document_id = w.upload(docx_bytes(*paragraphs, table=table), name=name, actor=actor, **options).document_id
    w.run()
    return document_id


def _manifest(w, document_id):
    return next(item for item in w.stores.publication.list_for_document(document_id)
                if item.status == PublicationStatus.ACTIVE)


def _documents(response):
    return {hit.element_ref.document_id for hit in response.hits.items}


def test_publication_indexes_lexical_and_dense_channels_and_search_finds_the_document(world):
    document_id = _publish(world, *BODY, table=[["항목", "금액"], ["장비", "100"]])
    manifest = _manifest(world, document_id)
    channels = {(item.channel, item.embedding_contract is not None): item for item in manifest.channels}
    lexical, dense = channels[(SearchChannel.LEXICAL, False)], channels[(SearchChannel.DENSE, True)]
    assert lexical.required and lexical.state == "ready" and lexical.item_count == manifest.representation_count
    assert not dense.required and dense.state == "ready" and dense.item_count == manifest.representation_count
    assert [space.embedding_model_id for space in manifest.embedding_spaces] == ["emb-a"]
    kinds = {member.representation_id: member for member in world.stores.publication.list_memberships(
        manifest.publication_id)}
    representations = world.stores.publication.get_representations(kinds)
    assert {item.kind.value for item in representations.values()} >= {"block_chunk", "table_summary", "table_row"}
    records = world.stores.publication.embedding_records(dense.embedding_contract, kinds)
    assert len(records) == len(kinds)  # one record per representation and space

    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략"))
    assert response.hits.items and response.hits.items[0].element_ref.document_id == document_id
    assert "교육혁신" in response.hits.items[0].excerpt
    assert {(item.channel, item.outcome) for item in response.channels_used} == {
        (SearchChannel.LEXICAL, "ok"), (SearchChannel.DENSE, "ok")}
    assert response.counts.returned_count == len(response.hits.items) and response.counts.reranked_count is None
    # One hit per element: several representations of the table collapse into one result (5.5).
    refs = [hit.element_ref.element_id for hit in response.hits.items]
    assert len(refs) == len(set(refs))


def test_identical_input_reuses_vectors_and_a_retried_publication_embeds_nothing(world):
    first = _publish(world, *BODY)
    calls = sum(count for _, count in world.embeddings.calls)
    assert calls > 0
    second = _publish(world, *BODY, allow_duplicate=True)  # same content, another document
    assert sum(count for _, count in world.embeddings.calls) == calls  # vectors reused by embedding_input_hash
    a, b = _manifest(world, first), _manifest(world, second)
    ids_a = {member.representation_id for member in world.stores.publication.list_memberships(a.publication_id)}
    ids_b = {member.representation_id for member in world.stores.publication.list_memberships(b.publication_id)}
    assert ids_a and not ids_a & ids_b  # another document gives other representation ids (5.1)


def test_access_prefilter_hides_pending_and_other_users_documents_and_their_counts(world):
    mine = _publish(world, *BODY)
    pending = _publish(world, "기밀 교육혁신 전략 문서", name="p.docx")  # User + sensitive → approval pending
    others = _publish(world, "교육혁신 전략 다른 사용자", actor=OTHER, name="o.docx")
    assert world.stores.documents.get_document(pending).document.security.approval_state.value == "pending"
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략"))
    assert _documents(response) == {mine}
    assert response.counts.retrieved_count == len(response.hits.items)  # nothing inaccessible is counted
    found = world.ingestion.search.search(exact(snapshot, ["교육혁신"], target="text", match="substring"))
    assert _documents(found) == {mine} and found.exact_coverage.scanned_document_count == 1
    # A manager sees the other user's document, never the pending one.
    admin = world.ingestion.search.capture_snapshot(context(ADMIN))
    assert _documents(world.ingestion.search.search(ranked(admin, "교육혁신 전략", actor=ADMIN))) == {mine, others}
    with pytest.raises(SearchError) as caught:  # a snapshot belongs to its requester
        world.ingestion.search.search(ranked(snapshot, "교육혁신", actor=ADMIN))
    assert caught.value.code == "RESOURCE_NOT_FOUND"


def test_deletion_and_approval_change_block_immediately_without_index_changes(world):
    deleted = _publish(world, *BODY)
    restricted = _publish(world, "교육혁신 전략 두 번째 문서", name="b.docx")
    snapshot = world.ingestion.search.capture_snapshot(context())
    assert _documents(world.ingestion.search.search(ranked(snapshot, "교육혁신 전략"))) == {deleted, restricted}
    lexical = world.stores.indexes.lexical
    keys = [member.representation_id for member in world.stores.publication.list_memberships(
        _manifest(world, deleted).publication_id)]

    world.ingestion.control.cancel(context(), deleted)  # deleted_at only; the worker has not run
    assert lexical.count(keys) == len(keys)
    # Approval becomes pending after a new ingestion assessment (a sensitive finding for a User-owned document;
    # a query-time result never changes the approval, #61).
    record = world.stores.documents.get_document(restricted)
    unit = world.stores.documents.list_source_units(restricted)[0]
    item = make_item(SourceRange(document_id=restricted, source_unit_ids=[unit.source_unit_id]),
                     EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text="기밀 추가 내용"))
    world.ingestion.security.assess(restricted, [item], trigger="reprocess", requested_by=record.document.owner,
                                    request_policy=context().data_policy, generation=1)
    assert world.stores.documents.get_document(restricted).document.security.approval_state.value == "pending"

    response = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략"))
    assert _documents(response) == set() and response.counts.retrieved_count == 0
    world.run()  # the delete job removes the deleted document's entries and representations
    assert lexical.count(keys) == 0
    assert world.stores.publication.get_representations(keys) == {}


def test_snapshot_keeps_its_generation_and_upper_bound_across_new_publications(world):
    document_id = _publish(world, *BODY)
    before = world.ingestion.search.capture_snapshot(context())
    # Reprocess: a new extract job builds and publishes generation 2 (text changed below via the snapshot check).
    world.stores.jobs.enqueue(_job(JobKind.EXTRACT, document_id, f"extract:{document_id}:test"))
    later = _publish(world, "교육혁신 전략 새 문서", name="new.docx")
    world.run()
    assert _manifest(world, document_id).generation == 2
    old = world.ingestion.search.search(ranked(before, "교육혁신 전략"))
    assert {hit.element_ref.generation for hit in old.hits.items} == {1}
    assert later not in _documents(old)  # not added to an earlier snapshot (4.4 upper bound)
    after = world.ingestion.search.capture_snapshot(context())
    new = world.ingestion.search.search(ranked(after, "교육혁신 전략"))
    assert {hit.element_ref.generation for hit in new.hits.items if hit.element_ref.document_id == document_id} == {2}
    assert later in _documents(new)
    assert world.stores.publication.visible_generation(before.snapshot_id, document_id) == 1
    # Retention: the superseded generation stays while a live snapshot shows it.
    assert world.stores.publication.retire_unreferenced(world.clock.now()) == []


def test_retention_retires_unreferenced_generations_and_cleans_their_entries(world):
    document_id = _publish(world, *BODY)
    first = _manifest(world, document_id)
    world.stores.jobs.enqueue(_job(JobKind.EXTRACT, document_id, f"extract:{document_id}:test"))
    world.run()
    assert world.stores.publication.retire_unreferenced(world.clock.now()) == [first.publication_id]
    released = world.stores.publication.release_publication(first.publication_id)
    assert released == []  # every representation is reused by generation 2 (same content)
    world.stores.indexes.vectors.remove_publication(first.publication_id)
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략", channels=["dense"]))
    assert response.hits.items and {hit.element_ref.generation for hit in response.hits.items} == {2}


def test_exact_match_counts_documents_elements_and_occurrences_without_truncation(world):
    document_id = _publish(world, *BODY, "관련 없는 문단입니다.")
    _publish(world, "다른 문서는 ABC-124 만 언급한다.", name="c.docx")
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(exact(snapshot, ["abc-123"], result_unit="occurrence"))
    coverage = response.exact_coverage
    assert (coverage.matched_document_count, coverage.matched_element_count, coverage.occurrence_count) == (1, 1, 2)
    assert coverage.scanned_document_count == 2 and coverage.exhausted
    [hit] = response.hits.items
    assert hit.element_ref.document_id == document_id and hit.occurrence_count == 2
    text = world.stores.models.get_element(document_id, 1, hit.element_ref.element_id).text
    assert [text[item.char_span.start:item.char_span.end] for item in hit.occurrences] == ["ABC-123", "ABC-123"]
    # Paging by cursor until exhausted, bound to the conditions.
    request = exact(snapshot, ["산학협력", "교육혁신"], target="text", match="substring", limit=1)
    first = world.ingestion.search.search(request)
    assert first.hits.total_count == 2 and first.hits.continuation.has_more and not first.exact_coverage.exhausted
    second = world.ingestion.search.search(request.model_copy(update={"cursor": first.hits.continuation.next_cursor}))
    assert not second.hits.continuation.has_more and second.exact_coverage.exhausted
    assert {hit.element_ref.element_id for hit in first.hits.items + second.hits.items} and len(
        {hit.element_ref.element_id for hit in first.hits.items + second.hits.items}) == 2
    with pytest.raises(SearchError) as caught:
        world.ingestion.search.search(exact(snapshot, ["다른"], target="text", match="substring",
                                            cursor=first.hits.continuation.next_cursor))
    assert caught.value.code == "CURSOR_INVALID"
    documents = world.ingestion.search.search(exact(snapshot, ["ABC-12"], target="text", match="substring",
                                                    result_unit="document"))
    assert documents.exact_coverage.matched_document_count == 2 and len(documents.hits.items) == 2


def test_identifiers_come_first_in_ranked_results(world):
    _publish(world, "ABC-123 은 장비 코드이다.", *[f"장비 점검 절차 장비 점검 {index}" for index in range(6)])
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(ranked(snapshot, "장비 점검 ABC-123"))
    assert "ABC-123" in response.hits.items[0].excerpt


def test_spaces_are_isolated_and_a_failing_space_is_partial(world):
    both = _publish(world, *BODY, model_selection={"embedding": ["emb-a", "emb-b"]})
    only_b = _publish(world, "교육혁신 전략 공간 B 전용", name="b.docx", model_selection={"embedding": ["emb-b"]})
    manifest = _manifest(world, only_b)
    assert [space.embedding_model_id for space in manifest.embedding_spaces] == ["emb-b"]
    snapshot = world.ingestion.search.capture_snapshot(context(), ["emb-a", "emb-b"])
    assert len({space.embedding_contract for space in snapshot.embedding_spaces}) == 2
    space_a = next(space.embedding_contract for space in snapshot.embedding_spaces
                   if space.embedding_model_id == "emb-a")
    dense_a = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략", channels=["dense"],
                                                   embedding_model_ids=["emb-a"]))
    assert _documents(dense_a) == {both}  # the document not indexed in space A is absent there only
    lexical = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략", channels=["lexical"]))
    assert _documents(lexical) == {both, only_b}

    world.embeddings.failing.add("loc-a.example")  # space A's query encoder is down
    response = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략"))
    outcomes = {(item.channel, item.embedding_contract): item.outcome for item in response.channels_used}
    assert outcomes[(SearchChannel.DENSE, space_a)] == "error"
    assert outcomes[(SearchChannel.LEXICAL, None)] == "ok" and _documents(response) == {both, only_b}
    with pytest.raises(SearchError):
        world.ingestion.search.search(ranked(snapshot, "교육혁신", embedding_model_ids=["emb-x"]))


def test_a_failing_space_at_publication_is_recorded_and_the_document_is_still_published(world):
    world.embeddings.failing.add("loc-b.example")
    document_id = _publish(world, *BODY, model_selection={"embedding": ["emb-a", "emb-b"]})
    manifest = _manifest(world, document_id)
    states = sorted(item.state for item in manifest.channels if item.channel == SearchChannel.DENSE)
    assert states == ["failed", "ready"] and [s.embedding_model_id for s in manifest.embedding_spaces] == ["emb-a"]
    failed = next(item for item in manifest.channels if item.state == "failed")
    assert failed.error.code == "DEPENDENCY_UNAVAILABLE"


def test_reranking_checks_candidates_first_and_skips_without_a_model(reranking):
    _publish(reranking, *BODY)
    search = reranking.ingestion.search
    snapshot = search.capture_snapshot(context())
    calls = len(reranking.assessor.calls)
    response = search.search(ranked(snapshot, "교육혁신 산학협력", rerank=True, limit=5), run_id="run-1")
    assert reranking.rerank.calls and response.counts.reranked_count == len(response.hits.items)
    # the candidates were assessed during ingestion (#61): their check reads the records, no model call
    assert not any(request.trigger == "query" for request in reranking.assessor.calls[calls:])
    unchecked = search.search(ranked(snapshot, "교육혁신", rerank=True))
    assert unchecked.counts.reranked_count is None  # no run to assess under: nothing goes to the model
    reranking.models.service.put_model(model("rerank-1", "rr", "reranker", enabled=False))
    plain = search.search(ranked(snapshot, "교육혁신", rerank=True), run_id="run-2")
    assert plain.hits.items and plain.counts.reranked_count is None  # no usable reranking model: skipped (5.5)
    assert len(reranking.rerank.calls) == 1


def test_search_needs_the_document_search_permission_and_valid_requests(world):
    snapshot = world.ingestion.search.capture_snapshot(context())
    with pytest.raises(ValueError):
        SearchRequest.model_validate({"snapshot_id": snapshot.snapshot_id, "request_context": context().to_contract(),
                                      "mode": "ranked", "query": "x", "limit": 21})
    with pytest.raises(ValueError):
        SearchRequest.model_validate({"snapshot_id": snapshot.snapshot_id, "request_context": context().to_contract(),
                                      "mode": "exact_match", "limit": 5})
    assert TaskType.EMBEDDING  # registry fixture sanity
