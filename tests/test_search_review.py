"""Search review R01–R06, R08, R10 (contract 5.4–5.5, 3.13): exact match over the source content, normalization
and occurrence counting, publication membership updates across workers, the reranker's real input, channel
states of the publications, cursor stability across access changes, identifier protection before truncation,
and reranking failures."""
import threading
import unicodedata
from itertools import pairwise

from indexer.contract.capabilities import SearchChannel
from indexer.contract.publication import PublicationStatus
from indexer.search.vector_index import QdrantVectorIndex, VectorPoint

from tests.support.contract_suite import implementations
from tests.support.dataset_files import budget_xlsx as xlsx_bytes
from tests.support.ingestion import USER, context, docx_bytes
from tests.support.qdrant import qdrant_space
from tests.support.search import exact, ranked, search_world

world = implementations(memory=lambda request: search_world(request, "memory"),
                        postgres=lambda request: search_world(request, "postgres"))
reranking = implementations(memory=lambda request: search_world(request, "memory", reranker=True),
                            postgres=lambda request: search_world(request, "postgres", reranker=True))

BODY = ("대학 교육혁신 전략을 수립한다.", "산학협력 계획의 점검 코드는 ABC-123 이며 재점검도 ABC-123 으로 한다.")


def _publish(w, *paragraphs, name="a.docx", **options):
    document_id = w.upload(docx_bytes(*paragraphs), name=name, **options).document_id
    w.run()
    return document_id


def _manifest(w, document_id):
    return next(item for item in w.stores.publication.list_for_document(document_id)
                if item.status == PublicationStatus.ACTIVE)


# --- R01: exact match reads the source content, including dataset rows ---------------------------------------


def test_exact_match_finds_dataset_row_values_and_not_the_schema_text(world):
    document_id = world.upload(xlsx_bytes(), name="budget.xlsx").document_id
    world.run()
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(exact(snapshot, ["장비"], target="name", match="exact",
                                                   result_unit="occurrence"))
    [hit] = [item for item in response.hits.items if item.element_ref.document_id == document_id]
    assert hit.occurrence_count == 3  # the three 장비 rows of the dataset
    assert all(item.element_range.kind == "cell_range" for item in hit.occurrences)
    # The workbook has no image, chart, drawing or form part: nothing else could hold the value (`may_contain =
    # no`), so the scan of its source content is complete.
    assert response.exact_coverage.scope_completeness.state == "complete"
    assert [item.outcome for item in response.channels_used] == ["ok"]


# --- R02: normalization over the whole text, occurrences counted once ----------------------------------------


def test_decomposed_hangul_is_matched_and_mapped_to_its_source_characters(world):
    decomposed = unicodedata.normalize("NFD", "교육혁신")
    document_id = _publish(world, f"계획: {decomposed} 추진")
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(exact(snapshot, ["교육혁신"], target="text", match="substring",
                                                   result_unit="occurrence"))
    [hit] = response.hits.items
    text = world.stores.models.get_element(document_id, 1, hit.element_ref.element_id).text
    [occurrence] = hit.occurrences
    assert text[occurrence.char_span.start:occurrence.char_span.end] == decomposed


def test_one_occurrence_matching_several_values_is_counted_once(world):
    _publish(world, *BODY)
    snapshot = world.ingestion.search.capture_snapshot(context())
    response = world.ingestion.search.search(exact(snapshot, ["ABC-123", "abc-123"], result_unit="occurrence"))
    assert response.exact_coverage.occurrence_count == 2  # two places in the text, not four
    assert response.hits.items[0].occurrence_count == 2


# --- R03: publication membership across workers --------------------------------------------------------------


def _point(key: str) -> VectorPoint:
    return VectorPoint(representation_id=key, document_id="d1", vector=[1.0, 0.0], embedding_input_hash="h",
                       kind="block_chunk", element_type="text", page_numbers=None, excluded_from_fact_search=False)


def test_concurrent_membership_updates_keep_every_publication(request):
    client, prefix = qdrant_space(request)
    space = "sha256:space"
    # two workers on one store
    first, second = QdrantVectorIndex(client, prefix=prefix), QdrantVectorIndex(client, prefix=prefix)
    first.ensure_space(space, 2)
    first.upsert(space, "P1", [_point("r1")], [])
    read = first.stored
    others = []

    def read_then_let_the_other_worker_write(*args):
        current = read(*args)
        other = threading.Thread(target=lambda: second.upsert(space, "P3", [], ["r1"]))
        other.start()
        other.join(0.3)
        others.append(other)
        return current

    first.stored = read_then_let_the_other_worker_write
    first.upsert(space, "P2", [], ["r1"])
    others[0].join(10)
    found = second.stored(space, ["r1"])["r1"]
    assert found.complete and sorted(found.publications) == ["P1", "P2", "P3"]


# --- R04: the reranker gets only content that was assessed ------------------------------------------------------


def test_reranker_input_is_the_assessed_element_content(reranking):
    document_id = _publish(reranking, *BODY)
    search = reranking.ingestion.search
    snapshot = search.capture_snapshot(context())
    search.search(ranked(snapshot, "교육혁신 산학협력", rerank=True, limit=5))
    texts = {element.text for element in reranking.stores.models.list_elements(document_id, 1, limit=100).items}
    [sent] = reranking.rerank.calls
    assert sent and set(sent) <= texts  # no heading prefix or caption the check did not cover


# --- R05: channel states of the publications ----------------------------------------------------------------


def test_lost_space_collection_is_an_error_not_an_empty_result(world):
    _publish(world, *BODY)
    snapshot = world.ingestion.search.capture_snapshot(context())
    vectors = world.ingestion.search.indexes.vectors
    [space] = snapshot.embedding_spaces
    vectors._client.delete_collection(vectors.collection(space.embedding_contract))
    response = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략", channels=["dense"]))
    [dense] = response.channels_used
    assert dense.outcome == "error" and dense.error is not None and dense.completed_ranges == []


def test_space_that_failed_at_publication_is_reported_not_searched_as_empty(world):
    world.embeddings.failing.add("loc-b.example")
    _publish(world, *BODY, model_selection={"embedding": ["emb-a", "emb-b"]})
    world.embeddings.failing.clear()
    snapshot = world.ingestion.search.capture_snapshot(context(), ["emb-a", "emb-b"])
    space_b = next(item.embedding_contract for item in snapshot.embedding_spaces if item.embedding_model_id == "emb-b")
    response = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략", channels=["dense"],
                                                    embedding_model_ids=["emb-b"]))
    [dense] = [item for item in response.channels_used if item.embedding_contract == space_b]
    assert dense.outcome == "error" and dense.error is not None and dense.completed_ranges == []


def test_space_a_document_was_never_indexed_in_is_not_applicable(world):
    _publish(world, *BODY, model_selection={"embedding": ["emb-a"]})
    snapshot = world.ingestion.search.capture_snapshot(context(), ["emb-a", "emb-b"])
    space_b = next(item.embedding_contract for item in snapshot.embedding_spaces if item.embedding_model_id == "emb-b")
    response = world.ingestion.search.search(ranked(snapshot, "교육혁신 전략", channels=["dense"]))
    outcomes = {item.embedding_contract: item.outcome for item in response.channels_used}
    assert outcomes[space_b] == "not_applicable"


# --- R06: cursor stability ----------------------------------------------------------------------------------


def test_cursor_does_not_skip_results_after_an_access_change(world):
    first = _publish(world, "코드 XYZ-777 첫 문서")
    second = _publish(world, "코드 XYZ-777 둘째 문서", name="b.docx")
    third = _publish(world, "코드 XYZ-777 셋째 문서", name="c.docx")
    snapshot = world.ingestion.search.capture_snapshot(context())
    request = exact(snapshot, ["XYZ-777"], result_unit="document", limit=1)
    page = world.ingestion.search.search(request)
    assert [hit.element_ref.document_id for hit in page.hits.items] == [first]
    world.ingestion.control.cancel(context(USER), first)  # the returned document leaves the scope
    seen = []
    cursor = page.hits.continuation.next_cursor
    while cursor:
        page = world.ingestion.search.search(request.model_copy(update={"cursor": cursor}))
        seen += [hit.element_ref.document_id for hit in page.hits.items]
        cursor = page.hits.continuation.next_cursor
    assert seen == [second, third] and page.exact_coverage.exhausted


# --- R08: identifiers are protected before the candidate cut ------------------------------------------------


def test_identifier_candidate_survives_fusion_of_several_spaces(world):
    document_id = _publish(world, "ABC-123 은 장비 코드이다.", *[f"장비 점검 절차 안내 {index}" for index in range(40)],
                           model_selection={"embedding": ["emb-a", "emb-b"]})
    service = world.ingestion.search
    snapshot = service.capture_snapshot(context(), ["emb-a", "emb-b"])
    vectors = service.indexes.vectors
    search = vectors.search

    def dense_without_the_identifier(space, vector, scope, limit, ids=None):  # the spaces rank it below others
        hits = search(space, vector, scope, 1000, ids)
        texts = world.stores.publication.get_representations([key for key, _ in hits])
        return [(key, score) for key, score in hits if "ABC-123" not in texts[key].text][:limit]

    vectors.search = dense_without_the_identifier
    response = service.search(ranked(snapshot, "장비 점검 ABC-123"))
    assert response.hits.items and "ABC-123" in response.hits.items[0].excerpt
    assert {hit.element_ref.document_id for hit in response.hits.items} == {document_id}


# --- R10: reranking failure and requested-but-skipped reranking ---------------------------------------------


def test_reranker_failure_keeps_the_search_results(reranking):
    _publish(reranking, *BODY, *[f"교육혁신 추가 문단 {index}" for index in range(8)])
    search = reranking.ingestion.search
    snapshot = search.capture_snapshot(context())
    reranking.models.http.handlers["/rerank"] = lambda request: (500, {"error": "down"})
    response = search.search(ranked(snapshot, "교육혁신", rerank=True, limit=10))
    assert response.hits.items and response.counts.reranked_count is None
    assert response.rerank_error is not None
    assert len(response.hits.items) > 5  # not cut to the reranking size when nothing was reranked


# --- embedding inputs: representations independent of models, split per space -------------------------------


def _small_space(w, limit: int) -> None:
    from tests.support.models import model
    w.models.service.put_model(model("emb-a", "loc-a", "embedding", settings={
        "document_model": "doc-a", "query_model": "q-a", "dimension_count": 16, "batch_size": 4,
        "max_input_bytes": limit}))


def test_a_representation_the_model_cannot_take_whole_is_split_in_that_space_only(world):
    _small_space(world, 300)
    words = " ".join(f"항목{index:03d}" for index in range(150))  # ~1,350 bytes in one paragraph
    document_id = _publish(world, f"{words} 마지막키워드", model_selection={"embedding": ["emb-a", "emb-b"]})
    manifest = _manifest(world, document_id)
    dense = {item.embedding_contract: item for item in manifest.channels if item.channel == SearchChannel.DENSE}
    assert all(item.state == "ready" for item in dense.values())
    representations = world.stores.publication.list_memberships(manifest.publication_id)
    keys = [item.representation_id for item in representations]
    texts = world.stores.publication.get_representations(keys)
    assert all(len(item.text.encode()) > 300 for item in texts.values() if "마지막키워드" in item.text)
    vectors = world.ingestion.search.indexes.vectors
    space_a = next(space for space in dense if vectors.stored(space, keys)
                   and max(entry.part_count for entry in vectors.stored(space, keys).values()) > 1)
    stored = vectors.stored(space_a, keys)
    long_key = next(key for key, entry in stored.items() if entry.part_count > 1)
    points = vectors._client.retrieve(vectors.collection(space_a), list(stored[long_key].points.values()),
                                      with_payload=True)
    spans = sorted((point.payload["char_start"], point.payload["char_end"]) for point in points)
    text = texts[long_key].text
    assert spans[0][0] == 0 and spans[-1][1] == len(text)  # the parts cover the text: nothing cut
    assert all(text[end:start].strip() == "" for (_, end), (start, _) in pairwise(spans))
    other = next(space for space in dense if space != space_a)
    assert all(entry.part_count == 1 for entry in vectors.stored(other, keys).values())  # the other space: whole
    snapshot = world.ingestion.search.capture_snapshot(context(), ["emb-a"])
    response = world.ingestion.search.search(ranked(snapshot, "마지막키워드", channels=["dense"],
                                                    embedding_model_ids=["emb-a"]))
    handles = [(hit.element_ref.element_id, hit.representation_id) for hit in response.hits.items]
    assert len(handles) == len(set(handles))  # one hit per representation, its parts merged


def test_representations_do_not_depend_on_the_model_limit(world):
    long_paragraph = " ".join(f"단어{index:03d}" for index in range(300))
    first = _publish(world, long_paragraph)
    _small_space(world, 300)
    second = _publish(world, long_paragraph, name="b.docx", allow_duplicate=True)
    texts = []
    for document_id in (first, second):
        manifest = _manifest(world, document_id)
        keys = [item.representation_id for item in world.stores.publication.list_memberships(manifest.publication_id)]
        texts.append(sorted(item.text for item in world.stores.publication.get_representations(keys).values()))
    assert texts[0] == texts[1]


def test_late_write_of_a_released_publication_writes_nothing(request):
    client, prefix = qdrant_space(request)
    space = "sha256:space"
    index = QdrantVectorIndex(client, prefix=prefix)
    index.ensure_space(space, 2)
    index.upsert(space, "P1", [_point("r1")], [])
    index.remove(["r1"])  # retention released the representation
    assert not index.upsert(space, "P1", [_point("r1")], [], accepts=lambda: False)  # the publication is retired
    assert index.stored(space, ["r1"]) == {}


def test_the_reranker_reads_the_part_of_a_long_element_that_matched(reranking):
    filler = " ".join(f"일반 운영 항목 {index} 은 정기 점검 대상이다." for index in range(160))
    document_id = _publish(reranking, filler + " 마지막으로 위성통신 예산은 별도 편성한다.")
    search = reranking.ingestion.search
    snapshot = search.capture_snapshot(context())
    search.search(ranked(snapshot, "위성통신 예산", rerank=True, limit=5))
    [text] = [element.text for element in reranking.stores.models.list_elements(document_id, 1, limit=100).items
              if "위성통신" in element.text]
    [sent] = reranking.rerank.calls
    assert len(text) > 2000 and any("위성통신" in item and item in text for item in sent)
