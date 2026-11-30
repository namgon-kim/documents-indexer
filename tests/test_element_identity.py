"""Plan F-07 shared identification: generations, SourceUnitId and ElementId (contract 1.1, 2.6, 3.2)."""
import pytest
from indexer.chunking import normalize_elements
from indexer.element_types.identity import (
    LegacyJob,
    jobs_in_creation_order,
    legacy_element_ids,
    legacy_element_refs,
    legacy_evidence_kind,
    legacy_generations,
    legacy_source_range,
    legacy_source_unit,
    source_unit_id,
)
from indexer.store.errors import StoreError
from indexer.store.registration import register_document

from tests.support.contract_suite import implementations
from tests.support.store_data import USER, meta
from tests.support.stores import memory_stores, postgres_stores

stores = implementations(memory=memory_stores, postgres=postgres_stores)

RAW = [
    {"category": "heading1", "page": 1, "content": {"html": "<h1>개요</h1>", "text": "개요"},
     "coordinates": [{"x": 0.1, "y": 0.1}, {"x": 0.5, "y": 0.1}, {"x": 0.5, "y": 0.15}, {"x": 0.1, "y": 0.15}]},
    {"category": "paragraph", "page": 1, "content": {"html": "<p>첫 문단</p>", "text": "첫 문단"},
     "coordinates": [{"x": 0.1, "y": 0.2}, {"x": 0.9, "y": 0.2}, {"x": 0.9, "y": 0.3}, {"x": 0.1, "y": 0.3}]},
    {"category": "table", "page": 2, "content": {"html": "<table><tr><td>1</td></tr></table>", "text": "1"},
     "coordinates": [{"x": 0.1, "y": 0.4}, {"x": 0.9, "y": 0.4}, {"x": 0.9, "y": 0.6}, {"x": 0.1, "y": 0.6}]},
    {"category": "paragraph", "page": 2, "content": {"html": "<p>반복</p>", "text": "반복"}},
    {"category": "paragraph", "page": 2, "content": {"html": "<p>반복</p>", "text": "반복"}},
]
INSERTED = {"category": "paragraph", "page": 1, "content": {"html": "<p>새 문단</p>", "text": "새 문단"},
            "coordinates": [{"x": 0.1, "y": 0.7}, {"x": 0.9, "y": 0.7}, {"x": 0.9, "y": 0.8}, {"x": 0.1, "y": 0.8}]}


def test_f07_source_unit_id_is_deterministic_and_unique_in_document():
    first = source_unit_id("d1", "page", 1)
    assert first == source_unit_id("d1", "page", 1)
    assert len({first, source_unit_id("d1", "page", 2), source_unit_id("d1", "sheet", 1),
                source_unit_id("d2", "page", 1)}) == 4
    with pytest.raises(ValueError):
        source_unit_id("d1", "page", 0)
    with pytest.raises(ValueError):
        source_unit_id("d1", "folio", 1)


def test_f07_same_job_gives_same_element_ids_across_calls():
    elements = normalize_elements(RAW, source_format="pdf")
    first = legacy_element_ids(elements)
    assert first == legacy_element_ids(normalize_elements(RAW, source_format="pdf"))
    assert len(set(first)) == len(first)
    assert not {item["element_id"] for item in elements} & set(first)  # never the legacy e{n} sequence


def test_f07_element_ids_survive_legacy_renumbering():
    """2.6: an element made again on reprocessing keeps its id although the legacy `e{n}` shifted."""
    before = normalize_elements(RAW, source_format="pdf")
    after = normalize_elements([RAW[0], INSERTED, *RAW[1:]], source_format="pdf")
    assert [item["element_id"] for item in after][2] == "e3" != before[1]["element_id"]  # legacy ids moved
    old, new = legacy_element_ids(before), legacy_element_ids(after)
    assert new[0] == old[0] and new[2:] == old[1:]
    assert new[1] not in old


def test_f07_changed_section_title_is_a_new_element():
    elements = normalize_elements(RAW, source_format="pdf")
    renamed = normalize_elements([{**RAW[0], "content": {"html": "<h1>요약</h1>", "text": "요약"}}, *RAW[1:]],
                                 source_format="pdf")
    assert legacy_element_ids(renamed)[0] != legacy_element_ids(elements)[0]


def test_f07_xlsx_units_and_ranges():
    element = {"kind": "table", "text": "a", "xlsx_region": {"sheet": "B", "start": "A1", "end": "C4"},
               "office_location": {"kind": "xlsx_range", "sheet": "B", "start": "A1", "end": "C4"}}
    unit = legacy_source_unit(element, sheet_names=["A", "B"])
    assert (unit.unit_kind, unit.ordinal, unit.label) == ("sheet", 2, "B")
    source_range = legacy_source_range("d1", element, sheet_names=["A", "B"])
    location = source_range.source_locations[0]
    assert (location.sheet_name, location.a1_range) == ("B", "A1:C4")
    assert source_range.source_unit_ids == [source_unit_id("d1", "sheet", 2)]
    assert legacy_evidence_kind(element) == "table_value"
    with pytest.raises(ValueError):
        legacy_source_unit(element)  # sheet order unknown


def test_f07_units_of_office_and_unlocated_elements():
    assert legacy_source_unit({"office_location": {"kind": "pptx_slide", "slide": 3}}).ordinal == 3
    hwpx = legacy_source_unit({"office_location": {"kind": "hwpx_section", "section": "Contents/section0.xml"}})
    assert (hwpx.unit_kind, hwpx.ordinal) == ("section", 1)
    assert legacy_source_unit({"office_location": {"kind": "docx_block", "block": 4}}).unit_kind == "whole_file"
    assert legacy_source_unit({"text": "x"}).unit_kind == "whole_file"
    assert legacy_evidence_kind({"kind": "paragraph", "source_origin": "visual_analysis"}) == "image_text"
    assert legacy_evidence_kind({"kind": "paragraph", "source_origin": "visual_description"}) == "image_content"


def test_f07_element_refs_carry_generation_and_type():
    elements = normalize_elements(RAW, source_format="pdf")
    refs = legacy_element_refs("d1", 2, elements)
    assert [ref.element_type for ref in refs] == ["section", "text", "table", "text", "text"]
    assert {ref.generation for ref in refs} == {2}


def test_f07_jobs_are_ordered_by_creation():
    jobs = [{"job_id": "j3", "created_at": "2026-01-03T00:00:00+00:00"},
            LegacyJob("j1", "2026-01-01T00:00:00+00:00"), {"job_id": "j2", "created_at": "2026-01-02T00:00:00+00:00"}]
    assert jobs_in_creation_order(jobs) == ["j1", "j2", "j3"]


def test_f07_generations_are_persisted_and_never_renumbered(stores):
    register_document(stores.db, stores.documents, stores.security, meta("d1"))
    jobs = [{"job_id": "j2", "created_at": "2026-01-02"}, {"job_id": "j1", "created_at": "2026-01-01"}]
    assert legacy_generations(stores.documents, "d1", jobs) == {"j1": 1, "j2": 2}
    # j1 deleted, j2 retried in place, j3 created: recorded numbers stay, the new job continues after the max.
    assert legacy_generations(stores.documents, "d1", [jobs[0], {"job_id": "j3", "created_at": "2026-01-03"}]) == {
        "j1": 1, "j2": 2, "j3": 3}
    assert legacy_generations(stores.documents, "d1", []) == {"j1": 1, "j2": 2, "j3": 3}
    assert stores.documents.max_generation("d1") == 3
    assert stores.documents.max_generation("missing") is None


def test_f07_no_new_generation_for_deleted_document(stores):
    register_document(stores.db, stores.documents, stores.security, meta("d1"))
    legacy_generations(stores.documents, "d1", [{"job_id": "j1", "created_at": "1"}])
    stores.documents.mark_deleted("d1", USER)
    assert legacy_generations(stores.documents, "d1", [{"job_id": "j1", "created_at": "1"}]) == {"j1": 1}
    with pytest.raises(StoreError) as caught:
        legacy_generations(stores.documents, "d1", [{"job_id": "j2", "created_at": "2"}])
    assert caught.value.code == "DOCUMENT_NOT_FOUND"
