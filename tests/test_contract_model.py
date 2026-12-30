"""Contract 2 document model, 3.2 SourceUnit, 3.4 EvidenceCoverage, 3.5 Region, 3.7 Candidate, 3.10 capabilities,
4.1 DocumentGenerationState and 4.3 lineage: JSON round trip (Y / Y? / N), contract checks and read fallbacks."""
import json

import pytest
from indexer.contract.capabilities import DocumentCapabilities, OperationState, SearchChannelState
from indexer.contract.enums import (
    ElementType,
    RegionStatus,
    RelationType,
    RouteId,
    TableTrait,
    can_transition,
    table_complexity,
)
from indexer.contract.model import (
    DiagramExtension,
    DocumentOverview,
    Element,
    FigureExtension,
    FormExtension,
    ModelVersion,
    Relation,
    SemanticRelation,
    TableExtension,
    read_relation,
)
from indexer.contract.publication import (
    DocumentGenerationState,
    ElementLineage,
    LatestResolution,
    LineageMapping,
)
from indexer.contract.query import TableQuery
from indexer.contract.regions import REGION_QUALITY, Candidate, EvidenceCoverage, Region, SourceUnit
from indexer.contract.search import Representation, SearchFilter
from indexer.contract.tools import ReadInput
from indexer.contract.values import CheckedRange, Completeness, ElementRef, Provenance
from pydantic import TypeAdapter, ValidationError

PROVENANCE = {"origin": "parser", "route": "layout_analysis", "confidence": None}
LOCATION = {"document_id": "d1", "source_unit_id": "su1", "unit_kind": "page", "page_number": 2,
            "bbox": {"x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.4}}
REF = {"document_id": "d1", "generation": 1, "element_id": "el1", "element_type": "table"}
COMPLETE = {"state": "complete", "reasons": []}
UNKNOWN = {"state": "unknown", "reasons": ["degraded_property"],
           "unconfirmed_ranges": [{"document_id": "d1", "source_unit_ids": ["su1"]}]}
CELL = {"row": 0, "col": 0, "row_span": 1, "col_span": 2, "is_header": True, "provenance": PROVENANCE,
        "quality_status": "degraded", "value": {"raw": "구분", "value": "구분", "value_type": "text"}}
TABLE = {"table_kind": "data", "traits": ["merged_cells"], "table_complexity": 1, "row_count": 2,
         "column_count": 2, "fragments": [{"source_unit_id": "su1", "row_range": {"start_row": 0, "end_row": 1}}],
         "cells": [CELL, {**CELL, "row": 1, "col_span": 1, "is_header": False,
                          "value": {"raw": "12.5%", "value": "0.125", "value_type": "percent"}}],
         "axes": [{"axis_node_id": "c0.0", "orientation": "column", "level": 0, "label": "구분",
                   "parent_axis_node_id": None, "span": {"start_row": 1, "start_col": 0, "end_row": 1, "end_col": 1},
                   "is_total": False, "provenance": {"origin": "inferred", "confidence": None}}],
         "sum_checks": [{"total_cell": {"start_row": 1, "start_col": 1, "end_row": 1, "end_col": 1},
                         "component_cells": [], "stated": None, "computed": "3", "result": "not_computable"}],
         "representation": "grid"}


def element(**changes):
    return {"element_id": "el1", "document_id": "d1", "generation": 1, "element_type": "table",
            "parent_element_id": None, "order": 0, "text": "구분 | 12.5%", "source_locations": [LOCATION],
            "region_ids": ["rg1"], "provenance": PROVENANCE, "quality_status": "degraded",
            "extension": {"type": "table", "version": "1.0.0", "data": TABLE}} | changes


def roundtrip(model, data):
    first = model.model_validate(data).to_contract()
    second = model.model_validate(json.loads(json.dumps(first))).to_contract()
    assert first == second
    return first


def capabilities(generation=1):
    return {"generation": generation, "phase": "extracting", "search_channels": [
        {"channel": "lexical", "state": "unavailable", "reason": "index_pending"}],
            "representation_kinds": [], "exact_match_supported": False,
            "element_counts": {"table": {"degraded": 1}}, "table_trait_counts": {"merged_cells": 1},
            "operations": {"enumerate": {"state": "limited", "limitations": ["grid_unverified"]}},
            "relation_layers": ["structural"], "revision": {"validity": "unknown", "effective_date": None},
            "source_units": [{"unit_kind": "page", "count": 1}], "child_documents": []}


def test_2_5_element_round_trip_keeps_null_and_omits_absent():
    data = roundtrip(Element, element())
    assert data["parent_element_id"] is None and "text_role" not in data and "style" not in data
    table = TableExtension.model_validate(data["extension"]["data"])
    assert table.cells[1].value.value_type == "percent" and table.axes[0].parent_axis_node_id is None
    assert "hidden_rows" not in table.to_contract() and table.to_contract()["sum_checks"][0]["stated"] is None


def test_2_5_element_checks():
    with pytest.raises(ValidationError):  # text needs a role
        Element.model_validate(element(element_type="text", extension=None))
    with pytest.raises(ValidationError):  # extension type must match
        Element.model_validate(element(element_type="figure"))
    with pytest.raises(ValidationError):  # at least one source location
        Element.model_validate(element(source_locations=[]))
    with pytest.raises(ValidationError):  # locations of the same document
        Element.model_validate(element(source_locations=[{**LOCATION, "document_id": "d2"}]))


def test_0_4_unknown_element_type_reads_common_skeleton_only():
    stored = Element.model_validate(element(element_type="timeline",
                                            extension={"type": "timeline", "version": "9", "data": {"x": 1}}))
    assert stored.element_type == "timeline" and not stored.known_type and stored.extension is None
    assert Element.model_validate(element()).element_type is ElementType.TABLE


def test_2_5_2_table_checks():
    with pytest.raises(ValidationError):  # complexity is the highest trait grade
        TableExtension.model_validate({**TABLE, "table_complexity": 3})
    with pytest.raises(ValidationError):
        TableExtension.model_validate({**TABLE, "representation": "dataset"})
    with pytest.raises(ValidationError):  # cells inside the grid
        TableExtension.model_validate({**TABLE, "column_count": 1})
    assert table_complexity([TableTrait.MERGED_CELLS, TableTrait.PAGE_SPLIT]) == 3 and table_complexity([]) == 0


def test_2_5_figure_diagram_form_rules():
    with pytest.raises(ValidationError):  # chart regions are chart elements
        FigureExtension(figure_class="chart", image_object_key="k")
    with pytest.raises(ValidationError):  # descriptions are model_generated
        FigureExtension(figure_class="photo", image_object_key="k",
                        description={"text": "a", "provenance": PROVENANCE})
    node = {"node_id": "n1", "label": "A", "provenance": PROVENANCE}
    with pytest.raises(ValidationError):  # membership diagrams have no edges
        DiagramExtension(diagram_kind="membership", legend=[], nodes=[node], groups=[], edges=[
            {"edge_id": "e", "source_node_id": "n1", "target_node_id": "n1", "directed": True,
             "extraction_agreement": "not_applicable", "provenance": PROVENANCE}])
    form = roundtrip(FormExtension, {"form_state": "unknown", "fields": [
        {"field_id": "f1", "label": "동의", "field_kind": "checkbox", "check_state": "unknown",
         "provenance": PROVENANCE}]})
    assert "value" not in form["fields"][0]


def test_2_5_8_table_dataset_round_trip():
    from indexer.contract.datasets import TableDataset, dataset_id_for

    dataset = roundtrip(TableDataset, {
        "dataset_id": dataset_id_for("d1", 1, "e1"), "document_id": "d1", "generation": 1, "element_id": "e1",
        "status": "ready", "rules_version": "r1", "content_hash": "sha256:x",
        "source_location": {"document_id": "d1", "source_unit_id": "u1", "unit_kind": "sheet", "sheet_name": "S",
                            "a1_range": "A1:B3"},
        "columns": [{"ordinal": 0, "physical_name": "c0", "name": "금액(천원)", "sql_type": "DECIMAL(38,0)",
                     "value_type": "integer", "role": "attribute", "unit": "원", "scale": "1000",
                     "unit_state": "confirmed"}]})
    assert dataset["dataset_id"].startswith("ds_") and len(dataset["dataset_id"]) == 35


def relation(**changes):
    return {"relation_id": "r1", "document_id": "d1", "generation": 1, "relation_type": "caption_of",
            "layer": "structural", "source": {"element_ref": REF}, "target": {"element_ref": REF},
            "provenance": PROVENANCE, "evidence_locations": [LOCATION], "usable_as_evidence": True} | changes


def test_2_9_relation_rules_and_unknown_type_fallback():
    roundtrip(Relation, relation())
    with pytest.raises(ValidationError):  # one endpoint field
        Relation.model_validate(relation(source={"element_ref": REF, "document_id": "d1"}))
    with pytest.raises(ValidationError):  # semantic relations carry a label and are never evidence
        Relation.model_validate(relation(relation_type="semantic", layer="semantic", usable_as_evidence=False))
    with pytest.raises(ValidationError):
        SemanticRelation.model_validate(relation(relation_type="semantic", layer="semantic", semantic_label="x"))
    with pytest.raises(ValidationError):  # diagram_edge is a derived view
        Relation.model_validate(relation(relation_type="diagram_edge"))
    read = read_relation(relation(relation_type="supersedes_v9"))
    assert read.relation_type == RelationType.SEMANTIC and read.semantic_label == "supersedes_v9"
    assert read.usable_as_evidence is False


def test_2_10_overview_and_3_10_capabilities():
    overview = roundtrip(DocumentOverview, {"document_id": "d1", "generation": 1, "title": None, "issuer": None,
                                            "semantic_type": None, "document_date": None, "outline": [],
                                            "summary": None, "capabilities": capabilities()})
    assert overview["summary"] is None and overview["title"] is None
    with pytest.raises(ValidationError):
        DocumentOverview.model_validate({**overview, "capabilities": capabilities(generation=2)})
    with pytest.raises(ValidationError):  # limited states its limitations
        OperationState(state="limited", limitations=[])
    # 0.4 read fallback: a record of a later writer reads as `unsupported`, through every type that holds a state.
    assert OperationState.model_validate({"state": "later_value", "limitations": []}).state == "unsupported"
    assert SearchChannelState.model_validate({"channel": "dense", "state": "later_value"}).state == "unsupported"
    assert Completeness.model_validate({"state": "partial", "reasons": ["later_value"]}).reasons == ["unknown"]
    with pytest.raises(ValidationError):  # the fallback is for these types only
        SearchChannelState.model_validate({"channel": "later_value", "state": "available"})
    assert DocumentCapabilities.model_validate(capabilities()).operations["enumerate"].state == "limited"


def test_2_2_model_version():
    assert roundtrip(ModelVersion, {"core": "1.0.0", "extensions": {"table": "1.0.0"}}) == {
        "core": "1.0.0", "extensions": {"table": "1.0.0"}}


def coverage(**changes):
    return {"generation": 1, "evidence_kind": "table_value", "may_contain": "yes", "extracted": COMPLETE,
            "validated": UNKNOWN, "unverified_properties": ["cell_values"],
            "indexed": [{"channel": "lexical", "completeness": COMPLETE}]} | changes


def test_3_2_3_4_source_unit_and_coverage():
    unit = roundtrip(SourceUnit, {"source_unit_id": "su1", "document_id": "d1", "unit_kind": "page", "ordinal": 1,
                                  "source_layer": "image", "classification_state": "not_classified",
                                  "evidence_coverage": [coverage()]})
    assert "label" not in unit and unit["evidence_coverage"][0]["validated"]["state"] == "unknown"
    with pytest.raises(ValidationError):  # dense names its embedding space
        EvidenceCoverage.model_validate(coverage(indexed=[{"channel": "dense", "completeness": COMPLETE}]))
    with pytest.raises(ValidationError):  # before publication everything is unknown(not_published)
        EvidenceCoverage.model_validate(coverage(generation=None))
    gap = {"state": "unknown", "reasons": ["not_published"]}
    assert EvidenceCoverage.model_validate(coverage(generation=None, extracted=gap, validated=gap, indexed=[]))


def region(**changes):
    return {"region_id": "rg1", "document_id": "d1", "source_unit_id": "su1", "region_key": "rk1",
            "source_layer": "image", "content_type": "table", "table_kind": "data", "table_traits": [],
            "classification_confidence": None, "status": "degraded", "verified_properties": [],
            "unverified_properties": ["cell_values"], "evidence_kinds": ["table_value"],
            "input_hash": "sha256:00", "attempt_ids": ["a1"]} | changes


def test_3_5_region_and_status_transitions():
    data = roundtrip(Region, region())
    assert data["classification_confidence"] is None and "figure_class" not in data
    with pytest.raises(ValidationError):  # figure class only on figure regions
        Region.model_validate(region(figure_class="photo"))
    assert can_transition(RegionStatus.PROCESSING, RegionStatus.DEGRADED)
    assert can_transition(RegionStatus.DEGRADED, RegionStatus.USER_VERIFIED)
    assert not can_transition(RegionStatus.DETECTED, RegionStatus.ACCEPTED)
    assert not can_transition(RegionStatus.DEFERRED, RegionStatus.ACCEPTED)
    assert REGION_QUALITY[RegionStatus.FAILED] == "unprocessed" and REGION_QUALITY[RegionStatus.EXCLUDED] is None


def test_3_7_candidate_uses_contract_field_name_schema():
    data = roundtrip(Candidate, {"candidate_id": "c1", "region_id": "rg1", "attempt_id": "a1", "element_type": "text",
                                 "schema": {"name": "text", "version": "1"}, "data": {"text": "x"}})
    assert data["schema"] == {"name": "text", "version": "1"} and "schema_" not in data


def test_3_6_route_ids_are_registered_values():
    assert Provenance(origin="parser", route="layout_analysis", confidence=None).route is RouteId.LAYOUT_ANALYSIS
    with pytest.raises(ValidationError):
        Provenance(origin="parser", route="mystery_route", confidence=None)


def test_4_1_generation_state_and_4_3_lineage():
    state = roundtrip(DocumentGenerationState, {"document_id": "d1", "active_generation": None,
                                                "active_publication_id": None, "latest_generation": 1,
                                                "deleted_at": None})
    assert state["active_generation"] is None
    with pytest.raises(ValidationError):
        DocumentGenerationState.model_validate({**state, "active_generation": 2, "active_publication_id": "p"})
    lineage = roundtrip(ElementLineage, {"document_id": "d1", "from_generation": 1, "to_generation": 2, "mappings": [
        {"kind": "same", "from_element_ids": ["a"], "to_element_ids": ["a"]},
        {"kind": "split", "from_element_ids": ["b"], "to_element_ids": ["b1", "b2"]},
        {"kind": "added", "from_element_ids": [], "to_element_ids": ["c"]}]})
    assert len(lineage["mappings"]) == 3
    with pytest.raises(ValidationError):
        LineageMapping(kind="split", from_element_ids=["b"], to_element_ids=["b1"])
    with pytest.raises(ValidationError):
        ElementLineage.model_validate({**lineage, "to_generation": 1})
    assert LatestResolution(state="removed", element_refs=[]).to_contract() == {"state": "removed",
                                                                                "element_refs": []}


UNKNOWN_REF = {"document_id": "d1", "generation": 1, "element_id": "el1", "element_type": "timeline"}


@pytest.mark.parametrize("model,data", [
    (ElementRef, UNKNOWN_REF),
    (LatestResolution, {"state": "same", "element_refs": [UNKNOWN_REF]}),
    (Representation, {"representation_id": "r1", "kind": "block_chunk", "document_id": "d1", "element_ids": ["el1"],
                      "text": "본문", "representation_version": "1", "element_type": "timeline",
                      "section_element_id": None, "excluded_from_fact_search": False, "content_hash": "sha256:a"}),
    (ModelVersion, {"core": "1.0.0", "extensions": {"timeline": "9"}}),
    (DocumentCapabilities, capabilities() | {"element_counts": {"timeline": {"degraded": 1}}})])
def test_0_4_a_stored_record_naming_an_unknown_element_type_is_read(model, data):
    assert "timeline" in json.dumps(roundtrip(model, data))


def test_0_4_an_unknown_reference_among_ranges_stays_an_element_reference():
    """`ElementRef | SourceRange`: failing to read the reference must not turn it into its document's range."""
    assert isinstance(TypeAdapter(CheckedRange).validate_python(UNKNOWN_REF), ElementRef)


@pytest.mark.parametrize("model,data", [
    (ReadInput, {"mode": "view", "element_ref": UNKNOWN_REF}),
    (ReadInput, {"mode": "elements", "element_refs": [UNKNOWN_REF]}),
    (ReadInput, {"mode": "scan", "scan_scope": [UNKNOWN_REF],
                 "scan_conditions": [{"target": "text", "values": ["예산"], "normalization": [],
                                      "match": "token"}]}),
    (SearchFilter, {"section_refs": [UNKNOWN_REF]}),
    (SearchFilter, {"element_types": ["timeline"]}),
    (TableQuery, {"tables": [{"alias": "t1", "target": UNKNOWN_REF}], "sql": "select 1", "interpretation": "x"})])
def test_0_4_a_request_naming_an_unknown_element_type_is_refused(model, data):
    with pytest.raises(ValidationError, match="element_type"):
        model.model_validate(data)
