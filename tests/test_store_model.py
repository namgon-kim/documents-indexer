"""Contract 4.5 ModelStore and DatasetStore (plan P-03, P-05, P-17) on memory and PostgreSQL."""
from datetime import timedelta

import pytest
from indexer.contract.datasets import DatasetGeneration, TableDataset
from indexer.contract.enums import ElementType
from indexer.contract.model import Element
from indexer.contract.source_units import EvidenceKind
from indexer.ingestion.model_build import BuildOptions, build_model, lineage_between
from indexer.ingestion.parser_output import ParserOutput
from indexer.store.errors import StoreError
from indexer.store.registration import register_document

from tests.support.contract_suite import implementations
from tests.support.store_data import USER, meta
from tests.support.stores import memory_stores, postgres_stores

stores = implementations(memory=memory_stores, postgres=postgres_stores)
TTL = timedelta(minutes=5)
TABLE = "<table><tr><th>항목</th><th>금액</th></tr><tr><td>A</td><td>1,000</td></tr></table>"


def box(x0, y0, x1, y1):
    return [{"x": x0, "y": y0}, {"x": x1, "y": y1}]


def parser_elements(extra=()):
    return [
        {"id": 1, "page": 1, "category": "heading1", "content": {"html": "<h1>1. 개요</h1>", "text": "1. 개요"},
         "coordinates": box(0.1, 0.05, 0.9, 0.08)},
        {"id": 2, "page": 1, "category": "paragraph", "content": {"html": "<p>본문</p>", "text": "본문"},
         "coordinates": box(0.1, 0.1, 0.9, 0.2)},
        {"id": 3, "page": 1, "category": "caption", "content": {"html": "", "text": "표 1 예산"},
         "coordinates": box(0.1, 0.25, 0.5, 0.27)},
        {"id": 4, "page": 2, "category": "table", "content": {"html": TABLE, "text": ""},
         "coordinates": box(0.1, 0.3, 0.9, 0.6)},
        *extra]


def model(generation=1, extra=()):
    output = ParserOutput(document_id="d1", format="pdf", provider="upstage", elements=parser_elements(extra),
                          page_count=2)
    return build_model(output, BuildOptions(generation=generation, attempt_id=f"a{generation}"))


def prepared(stores, document_id="d1"):
    if stores.documents.get_document(document_id) is None:
        register_document(stores.db, stores.documents, stores.security, meta(document_id))
    generation = stores.models.issue_generation(document_id)
    lease = stores.models.generation_leases.acquire((document_id, generation), "worker-1", TTL)
    return generation, lease.fencing_token


def write_all(stores, build, generation, token, **extra):
    stores.models.write_generation("d1", generation, fencing_token=token, elements=build.elements,
                                   relations=build.relations, source_units=build.source_units,
                                   evidence_coverage=build.evidence_coverage, overview=build.overview,
                                   model_version=build.model_version, **extra)


def code(call) -> str:
    with pytest.raises(StoreError) as caught:
        call()
    return caught.value.code


def test_p05_generations_are_issued_per_document_monotonically(stores):
    register_document(stores.db, stores.documents, stores.security, meta("d1"))
    register_document(stores.db, stores.documents, stores.security, meta("d2"))
    assert stores.models.generation_state("d1").latest_generation is None
    assert [stores.models.issue_generation("d1") for _ in range(3)] == [1, 2, 3]
    assert stores.models.issue_generation("d2") == 1
    state = stores.models.generation_state("d1")
    assert (state.latest_generation, state.active_generation, state.deleted_at) == (3, None, None)
    assert stores.models.get_generation("d1", 2).status == "preparing"
    assert code(lambda: stores.models.issue_generation("missing")) == "DOCUMENT_NOT_FOUND"
    stores.documents.mark_deleted("d2", USER)
    assert code(lambda: stores.models.issue_generation("d2")) == "DOCUMENT_NOT_FOUND"


def test_4_5_write_generation_round_trip(stores):
    build = model()
    generation, token = prepared(stores)
    write_all(stores, build, generation, token)
    for element in build.elements:
        assert stores.models.get_element("d1", generation, element.element_id) == element
    assert stores.models.list_source_units("d1", generation) == build.source_units
    assert stores.models.get_evidence_coverage("d1", generation) == build.evidence_coverage
    assert stores.models.get_overview("d1", generation) == build.overview
    assert stores.models.list_relations("d1", generation) == build.relations
    assert stores.models.get_generation("d1", generation).model_version == build.model_version
    assert stores.models.get_element("d1", generation, "el_missing") is None
    table = next(e for e in build.elements if e.element_type == ElementType.TABLE)
    assert stores.models.get_element("d1", generation, table.element_id).extension.data["cells"]


def test_2_10_the_type_of_a_sealed_generation_is_completed_once(stores):
    build = model()
    generation, token = prepared(stores)
    write_all(stores, build, generation, token)
    stores.models.seal_generation("d1", generation, token)
    assert stores.models.get_overview("d1", generation).semantic_type is None
    stores.models.complete_overview("d1", generation, "계약서")
    stores.models.complete_overview("d1", generation, "계약서")  # the same value again: nothing
    assert stores.models.get_overview("d1", generation).semantic_type == "계약서"
    assert code(lambda: stores.models.complete_overview("d1", generation, "보고서")) == "GENERATION_NOT_PREPARING"
    assert code(lambda: stores.models.complete_overview("d1", generation + 1, "계약서")) == "RESOURCE_NOT_FOUND"
    assert stores.models.get_overview("d1", generation).semantic_type == "계약서"


def test_2_10_an_overview_analysis_is_kept_as_the_structure_it_was_told_in(stores):
    prepared(stores)
    stores.models.put_overview_analysis("d1", "overview-2+a", "ko", "계획서")
    stores.models.put_overview_analysis("d1", "overview-2+a", "en", "보고서")  # the same input: the first stands
    stores.models.put_overview_analysis("d1", "overview-2+b", None, "규정")  # null stays null
    assert stores.models.get_overview_analyses("d1", ["overview-2+a", "overview-2+b", "overview-2+c"]) == {
        "overview-2+a": ("ko", "계획서"), "overview-2+b": (None, "규정")}
    assert stores.models.get_overview_analyses("d1", []) == {}
    assert stores.models.get_overview_analyses("d2", ["overview-2+a"]) == {}


def test_4_5_split_loading_is_idempotent_and_conflicts_are_rejected(stores):
    build = model()
    generation, token = prepared(stores)
    half = len(build.elements) // 2
    stores.models.write_generation("d1", generation, fencing_token=token, source_units=build.source_units)
    stores.models.write_generation("d1", generation, fencing_token=token, elements=build.elements[:half])
    write_all(stores, build, generation, token)  # retry of everything: no-op for what exists
    page = stores.models.list_elements("d1", generation, limit=1000)
    assert sorted(e.element_id for e in page.items) == sorted(e.element_id for e in build.elements)
    changed = build.elements[0].model_copy(update={"text": "다른 내용"})
    assert code(lambda: stores.models.write_generation("d1", generation, fencing_token=token,
                                                       elements=[changed])) == "INVALID_REQUEST"
    assert code(lambda: stores.models.write_generation(
        "d1", generation, fencing_token=token,
        overview=build.overview.model_copy(update={"title": "다른 제목"}))) == "INVALID_REQUEST"
    other_generation = build.elements[0].model_copy(update={"generation": 9})
    assert code(lambda: stores.models.write_generation("d1", generation, fencing_token=token,
                                                       elements=[other_generation])) == "INVALID_REQUEST"
    orphan = {"su_unknown": build.evidence_coverage[build.source_units[0].source_unit_id]}
    assert code(lambda: stores.models.write_generation("d1", generation, fencing_token=token,
                                                       evidence_coverage=orphan)) == "INVALID_REQUEST"


def test_4_5_fencing_deleted_document_and_sealed_generation(stores):
    build = model()
    generation, token = prepared(stores)
    assert code(lambda: write_all(stores, build, generation, token + 1)) == "STALE_WORKER"
    stores.clock.advance(minutes=10)  # the lease expired
    assert code(lambda: write_all(stores, build, generation, token)) == "STALE_WORKER"
    token = stores.models.generation_leases.acquire(("d1", generation), "worker-2", TTL).fencing_token
    write_all(stores, build, generation, token)
    stores.models.seal_generation("d1", generation, token)
    stores.models.seal_generation("d1", generation, token)  # idempotent
    record = stores.models.get_generation("d1", generation)
    assert record.status == "sealed" and record.sealed_at is not None
    assert code(lambda: write_all(stores, build, generation, token)) == "GENERATION_NOT_PREPARING"
    second, second_token = prepared(stores)
    assert code(lambda: stores.models.seal_generation("d1", second, second_token)) == "INVALID_REQUEST"
    stores.documents.mark_deleted("d1", USER)
    assert code(lambda: write_all(stores, model(second), second, second_token)) == "DOCUMENT_NOT_FOUND"
    assert stores.models.get_element("d1", generation, build.elements[0].element_id) == build.elements[0]


def test_4_5_list_elements_filters_and_cursor(stores):
    build = model()
    generation, token = prepared(stores)
    write_all(stores, build, generation, token)
    section = next(e for e in build.elements if e.element_type == ElementType.SECTION)
    children = stores.models.list_elements("d1", generation, parent_element_id=section.element_id)
    assert [e.order for e in children.items] == list(range(len(children.items)))
    assert [e.element_id for e in stores.models.list_elements("d1", generation, parent_element_id=None).items] \
        == [section.element_id]
    tables = stores.models.list_elements("d1", generation, element_type=ElementType.TABLE)
    assert [e.element_type for e in tables.items] == ["table"]
    page2 = build.source_units[1].source_unit_id
    on_page2 = stores.models.list_elements("d1", generation, source_unit_id=page2).items
    assert on_page2 and all(e.source_locations[0].source_unit_id == page2 for e in on_page2)
    seen, cursor = [], None
    while True:
        page = stores.models.list_elements("d1", generation, cursor=cursor, limit=1)
        seen += [e.element_id for e in page.items]
        if not page.continuation.has_more:
            break
        cursor = page.continuation.next_cursor
    assert sorted(seen) == sorted(e.element_id for e in build.elements) and len(seen) == len(set(seen))
    assert code(lambda: stores.models.list_elements("d1", generation, element_type=ElementType.TEXT,
                                                    cursor=cursor)) == "CURSOR_INVALID"


def test_p05_lineage_between_generations(stores):
    first = model()
    generation, token = prepared(stores)
    write_all(stores, first, generation, token)
    stores.models.seal_generation("d1", generation, token)
    extra = {"id": 9, "page": 2, "category": "paragraph", "content": {"html": "<p>추가</p>", "text": "추가"},
             "coordinates": box(0.1, 0.7, 0.9, 0.8)}
    second = model(2, [extra])
    next_generation, next_token = prepared(stores)
    lineage = lineage_between("d1", generation, [e.element_id for e in first.elements], next_generation,
                              [e.element_id for e in second.elements])
    write_all(stores, second, next_generation, next_token, lineage=lineage)
    stored = stores.models.get_lineage("d1", generation, next_generation)
    assert stored == lineage and [m.kind for m in stored.mappings].count("added") == 1
    assert stores.models.get_lineage("d1", next_generation, generation) is None
    wrong = lineage.model_copy(update={"to_generation": 7})
    assert code(lambda: write_all(stores, second, next_generation, next_token, lineage=wrong)) == "INVALID_REQUEST"


def test_2_2_unknown_extension_versions_read_as_common_skeleton(stores):
    build = model()
    generation, token = prepared(stores)
    table = next(e for e in build.elements if e.element_type == ElementType.TABLE)
    newer = Element.model_validate({**table.to_contract(), "extension": {
        **table.extension.to_contract(), "version": "2.0.0"}})
    stores.models.write_generation("d1", generation, fencing_token=token, source_units=build.source_units,
                                   elements=[newer])
    reader = type(stores.models)(stores.db, readable_extension=lambda kind, version: version.startswith("1."))
    read = reader.get_element("d1", generation, table.element_id)
    assert read.extension is None and read.text == table.text
    assert stores.models.get_element("d1", generation, table.element_id).extension.version == "2.0.0"
    assert reader.list_elements("d1", generation, element_type=ElementType.TABLE).items[0].extension is None


def dataset(generation, *, content="sha256:a", status="ready"):
    return TableDataset.model_validate({
        "dataset_id": f"ds_{generation}", "document_id": "d1", "generation": generation, "element_id": "el1",
        "status": status, "rules_version": "r1", "content_hash": content if status == "ready" else None,
        "source_location": {"document_id": "d1", "source_unit_id": "su1", "unit_kind": "sheet",
                            "sheet_name": "S", "a1_range": "A1:B4"},
        "row_count": 3, "column_count": 2,
        "files": [{"layer": "records", "object_key": f"documents/d1/datasets/{generation}/ds/records.parquet",
                   "sha256": "x", "bytes": 10, "rows": 3}],
        "columns": [{"ordinal": 0, "physical_name": "c0", "name": "코드", "sql_type": "VARCHAR",
                     "value_type": "text", "role": "attribute"},
                    {"ordinal": 1, "physical_name": "c1", "name": "금액(천원)", "sql_type": "DECIMAL(38,0)",
                     "value_type": "integer", "role": "attribute", "unit": "원", "scale": "1000",
                     "unit_state": "confirmed"}]})


def test_table_dataset_register_is_idempotent_and_conflicts_are_rejected(stores):
    generation, token = prepared(stores)
    item = dataset(generation)
    assert stores.datasets.register(item, token) is True
    assert stores.datasets.register(item, token) is False  # the same content again: a no-op
    assert code(lambda: stores.datasets.register(dataset(generation, content="sha256:b"), token)) \
        == "DATASET_CONFLICT"
    assert code(lambda: stores.datasets.register(item, token + 1)) == "STALE_WORKER"
    stored = stores.datasets.get(item.dataset_id)
    assert stored.content_hash == item.content_hash and stored.columns[1].scale == 1000
    assert [found.dataset_id for found in stores.datasets.list_generation("d1", generation)] == [item.dataset_id]
    assert stores.datasets.generation("d1", generation) is None
    stores.datasets.record_generation(DatasetGeneration(document_id="d1", generation=generation, table_count=1,
                                                        ready_count=1, failed_count=0), token)
    assert stores.datasets.generation("d1", generation).complete
    assert stores.datasets.generations() == [("d1", generation)]
    assert stores.datasets.delete_generation("d1", generation) == [item.files[0].object_key]
    assert stores.datasets.list_generation("d1", generation) == []
    assert code(lambda: stores.datasets.get(item.dataset_id)) == "RESOURCE_NOT_FOUND"
    stores.datasets.register(item, token)
    assert stores.datasets.delete_document("d1") == [item.files[0].object_key]
    assert stores.datasets.generations() == []


def test_table_dataset_writes_follow_generation_and_document(stores):
    generation, token = prepared(stores)
    failed = dataset(generation, status="failed")
    stores.documents.mark_deleted("d1", USER)
    assert code(lambda: stores.datasets.register(failed, token)) == "DOCUMENT_NOT_FOUND"


def test_coverage_survives_storage_by_kind(stores):
    build = model()
    generation, token = prepared(stores)
    write_all(stores, build, generation, token)
    [unit] = [u for u in stores.models.list_source_units("d1", generation) if u.ordinal == 2]
    table_value = next(c for c in unit.evidence_coverage if c.evidence_kind == EvidenceKind.TABLE_VALUE)
    assert table_value.may_contain == "yes" and table_value.validated.reasons == ["degraded_property"]
