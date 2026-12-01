"""Search review round 2: R01-1 (dataset header cells and source rows), R02-1 (explicit identifiers), R03-1
(document deletion against late vector writes), R08-1 (identifier of any representation of an element), R11
(adaptive split on a provider's length error), R12 (query parts in batches), R13 (concurrent space creation),
R14 (access re-check before reranking), R15 (several models of one space in a snapshot)."""
import threading
from decimal import Decimal

from indexer.contract.capabilities import SearchChannel
from indexer.contract.model import Dataset, DatasetRow, Element
from indexer.contract.publication import PublicationStatus
from indexer.contract.search import ExactMatchCondition
from indexer.contract.values import TypedValue
from indexer.search.service import dataset_occurrences
from indexer.search.vector_index import QdrantVectorIndex, VectorPoint
from qdrant_client import QdrantClient

from tests.support.contract_suite import implementations
from tests.support.ingestion import USER, context, docx_bytes
from tests.support.search import exact, ranked, search_world

world = implementations(memory=lambda request: search_world(request, "memory"),
                        postgres=lambda request: search_world(request, "postgres"))
reranking = implementations(memory=lambda request: search_world(request, "memory", reranker=True),
                            postgres=lambda request: search_world(request, "postgres", reranker=True))
PROVENANCE = {"origin": "source", "confidence": None}


def _publish(w, *paragraphs, name="a.docx", **options):
    document_id = w.upload(docx_bytes(*paragraphs), name=name, **options).document_id
    w.run()
    return document_id


def _manifest(w, document_id):
    return next(item for item in w.stores.publication.list_for_document(document_id)
                if item.status == PublicationStatus.ACTIVE)


# --- R01-1 ----------------------------------------------------------------------------------------------------


def _header(row, col, text, col_span=1):
    return {"row": row, "col": col, "row_span": 1, "col_span": col_span, "is_header": True,
            "value": {"raw": text, "value": text, "value_type": "text"}, "provenance": PROVENANCE,
            "quality_status": "accepted"}


def _dataset_table():
    """Sheet rows: 1 title, 2 `계약정보` over A:B, 3 `계약번호`·`계약금액`, 4–5 data (table rows 0–4)."""
    location = {"document_id": "d1", "source_unit_id": "u1", "unit_kind": "sheet", "sheet_name": "계약",
                "a1_range": "A1:B5"}
    element = Element.model_validate({
        "element_id": "tb", "document_id": "d1", "generation": 1, "element_type": "table", "parent_element_id": None,
        "order": 0, "text": "계약정보 > 계약번호: 텍스트\n계약정보 > 계약금액: 정수", "source_locations": [location],
        "region_ids": [], "provenance": PROVENANCE, "quality_status": "accepted",
        "extension": {"type": "table", "version": "1.0.0", "data": {
            "table_kind": "data", "traits": [], "table_complexity": 0, "row_count": 5, "column_count": 2,
            "fragments": [{"source_unit_id": "u1", "row_range": {"start_row": 0, "end_row": 4}}],
            "cells": [_header(1, 0, "계약정보", 2), _header(2, 0, "계약번호"), _header(2, 1, "계약금액")],
            "axes": [], "sum_checks": [], "representation": "dataset", "dataset_id": "ds1"}}})
    dataset = Dataset.model_validate({
        "dataset_id": "ds1", "document_id": "d1", "generation": 1, "source_location": location,
        "columns": [{"ordinal": 0, "name": "계약정보 > 계약번호", "source_column": "A", "inferred_type": "text",
                     "is_identifier": True},
                    {"ordinal": 1, "name": "계약정보 > 계약금액", "source_column": "B", "inferred_type": "integer",
                     "is_identifier": False}], "row_count": 2, "header_row_count": 2})
    rows = [DatasetRow(row_index=index, source_row=4 + index, row_kind="data", hidden=False, values={
        0: TypedValue(raw=code, value=code, value_type="text"),
        1: TypedValue(raw=str(amount), value=Decimal(amount), value_type="integer", unit_state="unconfirmed")})
        for index, (code, amount) in enumerate([("CN-001", 100), ("CN-002", 200)])]
    return element, dataset, rows


def _condition(value, target="name"):
    return ExactMatchCondition(target=target, values=[value], normalization=["unicode_nfc"], match="exact")


def test_dataset_headers_are_the_source_cells_and_rows_their_source_rows():
    element, dataset, rows = _dataset_table()
    assert dataset_occurrences(element, dataset, rows, [_condition("계약정보 > 계약번호")]) == []  # generated name
    [header] = dataset_occurrences(element, dataset, rows, [_condition("계약정보")])
    assert (header.element_range.cell_range.start_row, header.source_location.a1_range) == (1, "A2")
    [value] = dataset_occurrences(element, dataset, rows, [_condition("CN-002", "identifier")])
    assert (value.element_range.cell_range.start_row, value.element_range.cell_range.start_col) == (4, 0)
    assert value.source_location.a1_range == "A5"


# --- R02-1 ----------------------------------------------------------------------------------------------------


def test_explicit_identifiers_of_any_shape_follow_the_requested_normalization(world):
    _publish(world, "등록 코드 ABC123 과 접수 번호 20260001 을 확인한다. 접두가 붙은 XABC123 은 다른 코드다.")
    snapshot = world.ingestion.search.capture_snapshot(context())
    search = world.ingestion.search.search
    found = search(exact(snapshot, ["abc123"], normalization=["case_fold"], result_unit="occurrence"))
    assert found.exact_coverage.occurrence_count == 1
    assert search(exact(snapshot, ["20260001"], normalization=[], result_unit="occurrence")
                  ).exact_coverage.occurrence_count == 1
    assert search(exact(snapshot, ["abc123"], normalization=[], result_unit="occurrence")
                  ).exact_coverage.occurrence_count == 0  # no case folding asked for


# --- R03-1 ----------------------------------------------------------------------------------------------------


def _point(key: str) -> VectorPoint:
    return VectorPoint(representation_id=key, document_id="d1", vector=[1.0, 0.0], embedding_input_hash="h",
                       kind="block_chunk", element_type="text", page_numbers=None, excluded_from_fact_search=False)


def test_document_removal_waits_for_a_membership_change_in_progress():
    client, space = QdrantClient(":memory:"), "sha256:space"
    writer, deleter = QdrantVectorIndex(client), QdrantVectorIndex(client)
    writer.ensure_space(space, 2)
    others = []

    def accepts():  # the check passed; the deletion starts before the write
        other = threading.Thread(target=lambda: deleter.remove_document("d1"))
        other.start()
        other.join(0.3)
        others.append(other)
        return True

    writer.upsert(space, "P1", [_point("r1")], [], accepts=accepts)
    others[0].join(10)
    assert writer.stored(space, ["r1"]) == {}  # the deletion ran after the write and removed it


def test_late_vector_write_of_a_deleted_document_writes_nothing(world):
    document_id = _publish(world, "교육혁신 전략 문서")
    manifest = _manifest(world, document_id)
    world.ingestion.control.cancel(context(USER), document_id)
    assert world.stores.publication.writable(manifest.publication_id) is False


# --- R08-1 ----------------------------------------------------------------------------------------------------


def test_identifier_in_a_non_leading_representation_of_an_element_counts(world):
    body = ("장비 운영 절차 " * 160) + "장비 식별자 ABC-123"
    target = _publish(world, body, model_selection={"embedding": ["emb-a", "emb-b"]})
    other = _publish(world, "장비 운영 절차 안내 장비 운영 절차", name="b.docx",
                     model_selection={"embedding": ["emb-a", "emb-b"]})
    service = world.ingestion.search
    snapshot = service.capture_snapshot(context(), ["emb-a", "emb-b"])
    vectors, publication = service.indexes.vectors, world.stores.publication
    search = vectors.search
    first_doc = {other: 0, target: 1}

    def dense(space, vector, scope, limit, ids=None):  # the other document first, the identifier chunk absent
        hits = search(space, vector, scope, 1000, ids)
        texts = publication.get_representations([key for key, _ in hits])
        kept = [(key, score) for key, score in hits if "ABC-123" not in texts[key].text]
        return sorted(kept, key=lambda item: first_doc[texts[item[0]].document_id])[:limit]

    vectors.search = dense
    response = service.search(ranked(snapshot, "장비 운영 절차 ABC-123"))
    assert response.hits.items[0].element_ref.document_id == target


# --- R11 ------------------------------------------------------------------------------------------------------


def test_provider_length_error_splits_further_and_the_split_is_kept(world):
    world.embeddings.max_bytes = 400  # the provider's limit; the model has none registered
    words = " ".join(f"항목{index:03d}" for index in range(120))
    first = _publish(world, words, model_selection={"embedding": ["emb-b"]})
    dense = [item for item in _manifest(world, first).channels if item.channel == SearchChannel.DENSE]
    assert [item.state for item in dense] == ["ready"]
    rejected = world.embeddings.rejected
    _publish(world, words + " 추가", name="b.docx", model_selection={"embedding": ["emb-b"]})
    assert world.embeddings.rejected == rejected  # the learned limit is applied up front afterwards


# --- R12 ------------------------------------------------------------------------------------------------------


def test_split_query_is_embedded_in_batches(world):
    from tests.support.models import model
    world.models.service.put_model(model("emb-a", "loc-a", "embedding", settings={
        "document_model": "doc-a", "query_model": "q-a", "dimension_count": 16, "batch_size": 2,
        "max_input_bytes": 256}))
    _publish(world, "교육혁신 전략 문서")
    snapshot = world.ingestion.search.capture_snapshot(context())
    query = " ".join(["교육혁신 전략"] * 60)  # many parts, more than one batch
    response = world.ingestion.search.search(ranked(snapshot, query, channels=["dense"]))
    assert [item.outcome for item in response.channels_used] == ["ok"]


# --- R13 ------------------------------------------------------------------------------------------------------


def test_space_created_meanwhile_by_another_worker_is_reused():
    client, space = QdrantClient(":memory:"), "sha256:space"
    first, second = QdrantVectorIndex(client), QdrantVectorIndex(client)
    exists = client.collection_exists
    calls = []

    def stale_exists(name):  # the other worker's creation is not seen yet by this check
        calls.append(name)
        if len(calls) == 1:
            first.ensure_space(space, 2)
            return False
        return exists(name)

    second._client = type("Client", (), {})()
    for attribute in ("create_collection", "get_collection", "create_payload_index"):
        setattr(second._client, attribute, getattr(client, attribute))
    second._client.collection_exists = stale_exists
    second.ensure_space(space, 2)  # does not fail on "already exists"


# --- R14 ------------------------------------------------------------------------------------------------------


def test_reranking_drops_a_document_that_became_inaccessible_during_the_checks(reranking):
    kept = _publish(reranking, "교육혁신 전략 첫 문서")
    lost = _publish(reranking, "교육혁신 전략 둘째 문서", name="b.docx")
    search = reranking.ingestion.search
    snapshot = search.capture_snapshot(context())
    ensure = search.security.ensure_assessed
    order = []

    def assess_then_delete(document_id, *args, **kwargs):
        result = ensure(document_id, *args, **kwargs)
        order.append(document_id)
        if len(order) == 1:  # while the next document is checked, the first one is deleted
            reranking.ingestion.control.cancel(context(USER), document_id)
        return result

    search.security.ensure_assessed = assess_then_delete
    search.search(ranked(snapshot, "교육혁신 전략", rerank=True), run_id="run-1")
    deleted = order[0]
    body = next(element.text for element in reranking.stores.models.list_elements(deleted, 1, limit=50).items
                if "문서" in element.text)
    assert body not in reranking.rerank.calls[-1]  # the deleted document's content never reached the model
    assert {kept, lost} >= set(order)


# --- R15 ------------------------------------------------------------------------------------------------------


def test_every_selected_model_of_a_shared_space_stays_selectable(world):
    from tests.support.models import model
    world.models.service.put_model(model("emb-c", "loc-a", "embedding", provider_model_name="emb-a", settings={
        "document_model": "doc-a", "query_model": "q-a", "dimension_count": 16, "batch_size": 4}))
    _publish(world, "교육혁신 전략 문서")
    snapshot = world.ingestion.search.capture_snapshot(context(), ["emb-a", "emb-c"])
    assert {item.embedding_model_id for item in snapshot.embedding_spaces} == {"emb-a", "emb-c"}
    response = world.ingestion.search.search(ranked(snapshot, "교육혁신", channels=["dense"],
                                                    embedding_model_ids=["emb-c"]))
    assert len([item for item in response.channels_used if item.channel == SearchChannel.DENSE]) == 1


# --- R11-1: split plans are fixed; a stored part of another plan is replaced ------------------------------------


def _part(key, index, count, digest, start, end):
    return VectorPoint(representation_id=key, document_id="d1", vector=[1.0, 0.0], embedding_input_hash=digest,
                       kind="block_chunk", element_type="text", page_numbers=None, excluded_from_fact_search=False,
                       part_index=index, part_count=count, char_start=start, char_end=end)


def test_parts_of_another_split_plan_are_replaced_not_mixed():
    client, space = QdrantClient(":memory:"), "sha256:space"
    index = QdrantVectorIndex(client)
    index.ensure_space(space, 2)
    index.upsert(space, "P1", [_part("r1", 0, 2, "old-0", 0, 50)], [])  # interrupted: part 1 never stored
    plan = [("new-0", 0, 25), ("new-1", 26, 50), ("new-2", 51, 75), ("new-3", 76, 100)]
    index.upsert(space, "P1", [_part("r1", i, 4, digest, start, end) for i, (digest, start, end) in enumerate(plan)],
                 [])
    points = client.retrieve(index.collection(space), list(index.stored(space, ["r1"])["r1"].points.values()),
                             with_payload=True)
    assert sorted((p.payload["embedding_input_hash"], p.payload["part_count"]) for p in points) == [
        (digest, 4) for digest, _, _ in plan]


def test_recorded_split_plan_is_kept_after_the_space_limit_is_lowered(world, monkeypatch):
    """T01: an indexing interrupted after its records keeps the recorded plan on retry, even after the space's
    limit was lowered, with the plan's input hashes and the publication's membership."""
    _small_space_limit(world, 300)
    words = " ".join(f"항목{index:03d}" for index in range(120))
    vectors = world.ingestion.search.indexes.vectors
    upsert = vectors.upsert

    def interrupted(space, publication_id, points, members, **options):  # part 0 only, then the worker dies
        from indexer.store.errors import store_error
        upsert(space, publication_id, [point for point in points if point.part_index == 0], members, **options)
        raise store_error("STALE_WORKER", "the worker stopped")  # nothing more is written; the lease expires

    monkeypatch.setattr(vectors, "upsert", interrupted)
    document_id = world.upload(docx_bytes(words), model_selection={"embedding": ["emb-a"]}).document_id
    world.run()
    monkeypatch.setattr(vectors, "upsert", upsert)
    snapshot_space = next(space for space in world.ingestion.search.capture_snapshot(
        context(), ["emb-a"]).embedding_spaces)
    space = snapshot_space.embedding_contract
    world.stores.publication.lower_space_input_limit(space, 120)  # another job learned a lower limit
    world.clock.advance(minutes=30)  # the lease expired: the publish job is reclaimed and retried
    world.stores.jobs.reclaim_expired()
    world.run()
    manifest = _manifest(world, document_id)
    keys = [item.representation_id for item in world.stores.publication.list_memberships(manifest.publication_id)]
    assert set(world.stores.publication.embedding_splits(space, keys).values()) == {300}
    from indexer.search.embedding import embedding_parts
    representations = world.stores.publication.get_representations(keys)
    for key, stored in vectors.stored(space, keys).items():
        plan = [(part.input_hash, part.start, part.end) for part in embedding_parts(representations[key], 300)]
        assert stored.matches(plan) and manifest.publication_id in stored.publications


def _small_space_limit(w, limit):
    from tests.support.models import model
    w.models.service.put_model(model("emb-a", "loc-a", "embedding", settings={
        "document_model": "doc-a", "query_model": "q-a", "dimension_count": 16, "batch_size": 4,
        "max_input_bytes": limit}))


# --- R16: lexical entries are written in the publication's write guard -------------------------------------------


def test_late_lexical_write_after_deletion_writes_nothing(world):
    from indexer.search.indexing import IndexWriter
    from indexer.store.errors import StoreError
    from indexer.store.jobs.interface import JobFence

    document_id = _publish(world, "교육혁신 전략 문서")
    manifest = _manifest(world, document_id)
    publication = world.stores.publication
    keys = [item.representation_id for item in publication.list_memberships(manifest.publication_id)]
    representations = list(publication.get_representations(keys).values())
    world.ingestion.control.cancel(context(USER), document_id)
    world.run()  # the delete job removed the document's index entries
    assert world.stores.indexes.lexical.count(keys) == 0
    writer = IndexWriter(publication, world.stores.models, world.stores.indexes)
    try:
        writer.index_lexical(manifest, representations, JobFence("old-job", 1))
    except StoreError:
        pass
    assert world.stores.indexes.lexical.count(keys) == 0


# --- R17: a run's query split is fixed with its snapshot ------------------------------------------------------


def test_limit_learned_after_the_snapshot_does_not_change_its_query_split(world):
    _publish(world, "교육혁신 전략 문서")
    search = world.ingestion.search
    snapshot = search.capture_snapshot(context())
    world.clock.advance(seconds=1)
    [space] = snapshot.embedding_spaces
    world.stores.publication.lower_space_input_limit(space.embedding_contract, 64)  # learned by another job
    query = " ".join(["교육혁신 전략"] * 10)  # ~200 bytes: several parts under 64 bytes
    before = len(world.embeddings.calls)
    search.search(ranked(snapshot, query, channels=["dense"]))
    [(model_name, inputs)] = world.embeddings.calls[before:]
    assert model_name == "q-a" and inputs == 1  # the snapshot's limit (none learned before it): the query whole


# --- R11-2: a rewritten point keeps its unreleased publications ------------------------------------------------


def test_rewritten_part_keeps_the_publications_it_belongs_to():
    client, space = QdrantClient(":memory:"), "sha256:space"
    index = QdrantVectorIndex(client)
    index.ensure_space(space, 2)
    index.upsert(space, "P1", [_part("r1", 0, 1, "old", 0, 10)], [])
    index.upsert(space, "P3", [_part("r1", 0, 1, "new", 0, 10)], [],
                 memberships=lambda keys: {"r1": {"P1", "P2"}})  # P2 unreleased member too; P4 retired is absent
    assert index.stored(space, ["r1"])["r1"].publications == {"P1", "P2", "P3"}


# --- R18: cleanup checks the representation is still unused at the deletion ------------------------------------


def test_cleanup_keeps_a_representation_a_newer_publication_uses():
    client, space = QdrantClient(":memory:"), "sha256:space"
    index = QdrantVectorIndex(client)
    index.ensure_space(space, 2)
    index.upsert(space, "P2", [_point("r1")], [])  # the newer publication brought r1 back
    index.remove(["r1"], unused=lambda keys: set())  # judged unused earlier, used again now
    assert index.stored(space, ["r1"])


def test_lexical_cleanup_keeps_a_representation_in_use(world):
    document_id = _publish(world, "교육혁신 전략 문서")
    manifest = _manifest(world, document_id)
    keys = [item.representation_id for item in world.stores.publication.list_memberships(manifest.publication_id)]
    world.stores.indexes.remove(keys, unused=world.stores.publication.unused_representations)
    assert world.stores.indexes.lexical.count(keys) == len(keys)


# --- R19: the result boundary judges access again ------------------------------------------------------------


def test_document_deleted_during_a_search_is_not_returned(world):
    kept = _publish(world, "코드 XYZ-777 첫 문서")
    lost = _publish(world, "코드 XYZ-777 둘째 문서", name="b.docx")
    search = world.ingestion.search
    snapshot = search.capture_snapshot(context())
    scan = search._scan

    def scan_then_delete(target, *args):  # the document is deleted while the search runs
        found = scan(target, *args)
        if target.document_id == lost:
            world.ingestion.control.cancel(context(USER), lost)
        return found

    search._scan = scan_then_delete
    response = search.search(exact(snapshot, ["XYZ-777"], result_unit="document"))
    assert {hit.element_ref.document_id for hit in response.hits.items} == {kept}
    assert response.exact_coverage.matched_document_count == 1 and response.exact_coverage.scanned_document_count == 1


# --- R20: the snapshot's upper bound is judged at the capture --------------------------------------------------


def test_document_that_lost_access_before_the_capture_is_not_in_the_snapshot(world):
    kept = _publish(world, "교육혁신 첫 문서")
    lost = _publish(world, "교육혁신 둘째 문서", name="b.docx")
    search = world.ingestion.search
    capture = world.stores.publication.capture_snapshot

    def capture_after_a_change(*args, **kwargs):  # access changes between the listing and the capture
        world.ingestion.control.cancel(context(USER), lost)
        return capture(*args, **kwargs)

    world.stores.publication.capture_snapshot = capture_after_a_change
    snapshot = search.capture_snapshot(context())
    ids = {row.visibility.document_id for row in world.stores.publication.snapshot_documents(snapshot.snapshot_id)}
    assert ids == {kept}


# --- R21: waiters of one process do not hold database connections ---------------------------------------------


def test_in_process_lock_is_taken_before_the_database_lock():
    client, order = QdrantClient(":memory:"), []
    index = QdrantVectorIndex(client)
    local = index._local

    def database_lock(name):
        from contextlib import contextmanager

        @contextmanager
        def held():
            order.append("database")
            yield
        return held()

    def local_lock(name):
        from contextlib import contextmanager

        @contextmanager
        def held():
            order.append("local")
            with local(name):
                yield
        return held()

    index.use_membership_lock(database_lock)
    index._local = local_lock
    index.ensure_space("sha256:space", 2)
    assert order == ["local", "database"]


# --- R19-1: candidates are chosen again from the documents still allowed ---------------------------------------


def test_candidates_are_reselected_when_documents_leave_during_a_search(world):
    crowded = _publish(world, *[f"교육혁신 전략 교육혁신 실행 {index}" for index in range(40)])
    quiet = _publish(world, "교육혁신 계획 문서", name="b.docx")
    search = world.ingestion.search
    snapshot = search.capture_snapshot(context())
    import indexer.search.service as service_module
    lexical = service_module.lexical_search
    calls = []

    def search_then_delete(*args, **kwargs):  # the crowded document is deleted while the search runs
        hits = lexical(*args, **kwargs)
        calls.append(len(hits))
        if len(calls) == 1:
            world.ingestion.control.cancel(context(USER), crowded)
        return hits

    service_module.lexical_search = search_then_delete
    try:
        response = search.search(ranked(snapshot, "교육혁신 전략 실행", channels=["lexical"]))
    finally:
        service_module.lexical_search = lexical
    assert {hit.element_ref.document_id for hit in response.hits.items} == {quiet}


# --- reranker input of a dataset table depends on its header cells --------------------------------------------


def test_dataset_table_rerank_check_covers_its_header_cells(world):
    from indexer.search.service import header_check_item, rerank_check_items
    from indexer.tools.query import cells_item, header_cells

    from tests.test_dataset_query import xlsx_bytes
    document_id = world.upload(xlsx_bytes(), name="budget.xlsx").document_id
    world.run()
    tables = world.stores.models.list_elements(document_id, 1, element_type="table").items
    [table] = [item for item in tables if item.extension and item.extension.data.get("representation") == "dataset"]
    items = rerank_check_items(table)
    assert len(items) == 2 and items[1] == header_check_item(table)
    dataset = world.stores.datasets.get_dataset(table.extension.data["dataset_id"]).dataset
    assert items[1].content_hash == cells_item(table, dataset, header_cells(table)).content_hash  # same as tools
