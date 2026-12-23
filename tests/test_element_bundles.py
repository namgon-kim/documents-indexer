"""Contract 2.7 type bundles: registration checks and each base bundle on parser-shaped candidates."""
from decimal import Decimal
from pathlib import Path

import pytest
from indexer.contract.capabilities import CapabilityState, Operation
from indexer.contract.enums import ElementType, TableKind, TableTrait
from indexer.contract.model import Element
from indexer.contract.regions import Candidate, Region
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import Provenance
from indexer.element_types import BuildContext, BundleRegistry, TypeBundleError, default_registry
from indexer.element_types.headings import number_label, resolve_hierarchy
from indexer.element_types.identity import element_ids
from indexer.element_types.table import cell_value
from indexer.element_types.text import TextBundle

FIXTURES = Path(__file__).parent / "fixtures"
PROVENANCE = Provenance(origin="parser", route="layout_analysis", confidence=None)
LOCATION = {"document_id": "d1", "source_unit_id": "su1", "unit_kind": "page", "page_number": 1}
REGISTRY = default_registry()


def region(content_type="text", status="degraded", **changes) -> Region:
    return Region.model_validate({
        "region_id": "rg1", "document_id": "d1", "source_unit_id": "su1", "region_key": "rk1",
        "source_layer": "image", "content_type": content_type, "classification_confidence": None,
        "status": status, "verified_properties": [], "unverified_properties": [], "evidence_kinds": [],
        "input_hash": "sha256:00", "attempt_ids": ["a1"]} | changes)


def candidate(element_type: ElementType, data: dict) -> Candidate:
    return Candidate(candidate_id="c1", region_id="rg1", attempt_id="a1", element_type=element_type,
                     schema=REGISTRY[element_type].candidate_schema, data=data)


def build(element_type: ElementType, data: dict, *, quality="degraded", related=None,
          content_type="text") -> Element:
    bundle = REGISTRY[element_type]
    item, area = candidate(element_type, data), region(content_type)
    ids = element_ids(bundle.identify(item, area))
    context = BuildContext(document_id="d1", generation=1, element_ids=tuple(ids), parent_element_id=None, order=0,
                           source_locations=(LOCATION,), provenance=PROVENANCE, quality_status=quality,
                           related=related or {})
    [element] = bundle.build_elements(item, area, context)
    return element


def test_2_7_default_registry_holds_first_pass_bundles():
    assert set(REGISTRY.element_types()) == {ElementType.TEXT, ElementType.SECTION, ElementType.TABLE,
                                             ElementType.FIGURE, ElementType.FORM}
    # 1.2.0: a dataset table records its check items, each with its subject (#61)
    assert REGISTRY.extension_versions()[ElementType.TABLE] == "1.2.0" and ElementType.TEXT not in \
        REGISTRY.extension_versions()
    assert EvidenceKind.TABLE_STRUCTURE in REGISTRY.evidence_kinds()


def test_2_7_registration_rejects_incomplete_bundles_and_keeps_previous():
    registry = BundleRegistry()
    registry.register(TextBundle())

    class Broken(TextBundle):
        extension_version = "1.0.0"  # text has no extension type

    class NoCapabilities:
        element_type = ElementType.TEXT
        extension_version = None
        candidate_schema = TextBundle.candidate_schema
        evidence_properties = TextBundle.evidence_properties
        identify = build_elements = properties = evidence_kinds = TextBundle.evidence_kinds

    for bundle in (Broken(), NoCapabilities()):
        with pytest.raises(TypeBundleError) as caught:
            registry.register(bundle)
        assert caught.value.error.code == "TYPE_BUNDLE_INVALID"
    assert type(registry.get(ElementType.TEXT)) is TextBundle
    assert registry.get("timeline") is None


def test_text_bundle_builds_role_and_no_operations():
    element = build(ElementType.TEXT, {"text": "본문", "text_role": "footnote"})
    assert element.text_role == "footnote" and element.extension is None and element.region_ids == ["rg1"]
    capabilities = REGISTRY[ElementType.TEXT].capabilities(element)
    assert all(state.state == CapabilityState.UNSUPPORTED for state in capabilities.operations.values())


def test_section_bundle_identity_follows_path_number_and_title():
    data = {"title": "1.2 범위", "level": 2, "level_origin": "inferred", "number_label": "1.2", "parents": ["1 개요"],
            "page_range": {"start": 3, "end": 4}}
    element = build(ElementType.SECTION, data)
    section = REGISTRY[ElementType.SECTION].extension(element)
    assert (section.level, section.number_label, section.page_range.end) == (2, "1.2", 4)
    assert build(ElementType.SECTION, data).element_id == element.element_id
    moved = build(ElementType.SECTION, {**data, "parents": ["2 기타"]})
    assert moved.element_id != element.element_id
    assert REGISTRY[ElementType.SECTION].properties(candidate(ElementType.SECTION, data)).inferred == ("level",)


def test_heading_rules_number_labels_and_flat_hierarchy():
    assert [number_label(text) for text in ("제12조 목적", "1-1-1 개요", "가. 범위", "Ⅲ 계획", "개요")] == [
        "제12조", "1-1-1", "가.", "Ⅲ", None]
    items = [{"kind": "heading", "text": text, "key": index} for index, text in enumerate(
        ["Ⅰ 서론", "1. 배경", "1.1 범위", "2. 목표", "본문"])]
    items[-1]["kind"] = "paragraph"
    resolve_hierarchy(items)
    assert [item.get("heading_level") for item in items[:4]] == [1, 2, 3, 2]
    assert items[-1]["heading_path"] == ["Ⅰ 서론", "2. 목표"]
    assert items[2]["heading_level_origin"] == "inferred"


def table_html():
    return (FIXTURES / "poc_q14_table.html").read_text(encoding="utf-8")


def test_table_bundle_grid_axes_and_traits_from_markup():
    element = build(ElementType.TABLE, {"html": table_html()}, content_type="table")
    table = REGISTRY[ElementType.TABLE].extension(element)
    assert table.row_count > 1 and table.column_count > 1 and table.representation == "grid"
    assert TableTrait.MERGED_CELLS in table.traits and table.table_complexity >= 1
    assert all(cell.row + cell.row_span <= table.row_count for cell in table.cells)
    assert all(axis.provenance.origin == "inferred" for axis in table.axes)
    assert element.text.count("\n") == table.row_count - 1
    properties = REGISTRY[ElementType.TABLE].properties(candidate(ElementType.TABLE, {"html": table_html()}))
    assert {"cell_values", "grid", "table_kind", "traits"} <= set(properties.produced)
    assert set(properties.inferred) <= {"axes", "table_kind", "traits"}


def test_table_bundle_cross_tab_caption_and_capabilities():
    html = ("<table><tr><th></th><th scope='col'>2024</th><th scope='col'>2025</th></tr>"
            "<tr><th scope='row'>매출</th><td>1,200</td><td>12.5%</td></tr></table>")
    element = build(ElementType.TABLE, {"html": html, "page_split": True}, related={"caption": "el_caption"},
                    content_type="table")
    table = REGISTRY[ElementType.TABLE].extension(element)
    assert table.table_kind == TableKind.CROSS_TAB and table.caption_element_id == "el_caption"
    assert TableTrait.PAGE_SPLIT in table.traits and table.table_complexity == 3
    row_axis = next(axis for axis in table.axes if axis.orientation == "row")
    assert row_axis.label == "매출" and row_axis.span.start_col == 1
    values = {(cell.row, cell.col): cell.value for cell in table.cells}
    # Decimals travel as JSON strings inside the extension data; `value_type` says how to read them (1.6).
    assert Decimal(values[1, 1].value) == 1200 and values[1, 1].unit_state == "unconfirmed"
    assert Decimal(values[1, 2].value) == Decimal("0.125") and values[1, 2].value_type == "percent"
    assert values[0, 0].value_type == "empty" and values[0, 0].raw is None
    operations = REGISTRY[ElementType.TABLE].capabilities(element).operations
    assert operations[Operation.ENUMERATE].state == CapabilityState.AVAILABLE  # a parser's grid is read (1.5)
    assert operations[Operation.AGGREGATE].state == CapabilityState.UNAVAILABLE
    unread = build(ElementType.TABLE, {"html": html}, quality="unprocessed", content_type="table")
    assert REGISTRY[ElementType.TABLE].capabilities(unread).operations[Operation.ENUMERATE].state == "limited"


def test_table_without_placeable_grid_keeps_text_only():
    element = build(ElementType.TABLE, {"html": "<table><tr><td rowspan='9'>x</td></tr></table>"},
                    content_type="table")
    assert element.extension is None and element.text == "x"
    assert all(state.state == "unsupported"
               for state in REGISTRY[ElementType.TABLE].capabilities(element).operations.values())


def test_cell_value_typing_is_conservative():
    assert cell_value("(1,234)", PROVENANCE).value_type == "text"
    assert cell_value("1.5", PROVENANCE).value_type == "decimal"
    assert cell_value(" 12 % ", PROVENANCE).value == Decimal("0.12")


def test_figure_bundle_extension_only_with_class_and_image():
    plain = build(ElementType.FIGURE, {"text": "그림 속 글자"}, content_type="figure")
    assert plain.extension is None and plain.text == "그림 속 글자"
    chart = build(ElementType.FIGURE, {"text": "", "figure_class": "chart", "image_object_key": "k"},
                  content_type="figure")
    assert chart.extension is None  # chart regions become chart elements, not figures
    photo = build(ElementType.FIGURE, {"text": "", "figure_class": "photo", "image_object_key": "assets/ab"},
                  related={"caption": "el_c"}, content_type="figure")
    extension = REGISTRY[ElementType.FIGURE].extension(photo)
    assert extension.image_object_key == "assets/ab" and extension.caption_element_id == "el_c"
    assert "ocr_text" not in extension.to_contract()


def test_form_bundle_fields_keep_unknown_check_state():
    data = {"form_state": "filled", "fields": [
        {"label": "성명", "field_kind": "text_input", "value": {"raw": "홍길동", "value": "홍길동", "value_type": "text"}},
        {"label": "동의", "field_kind": "checkbox", "check_state": "unknown"},
        {"label": "동의", "field_kind": "checkbox", "check_state": "checked"}]}
    element = build(ElementType.FORM, data, content_type="form")
    form = REGISTRY[ElementType.FORM].extension(element)
    assert [field.check_state for field in form.fields] == [None, "unknown", "checked"]
    assert len({field.field_id for field in form.fields}) == 3
    assert element.text.splitlines() == ["성명: 홍길동", "동의: unknown", "동의: checked"]
    operations = REGISTRY[ElementType.FORM].capabilities(element).operations
    assert operations[Operation.ENUMERATE].state == "available" and operations[Operation.SORT].state == "unsupported"


def test_2_2_bundle_ignores_extension_versions_it_does_not_read():
    element = build(ElementType.SECTION, {"title": "a", "level": 1, "parents": []})
    newer = Element.model_validate({**element.to_contract(), "extension": {
        **element.extension.to_contract(), "version": "2.0.0"}})
    assert REGISTRY[ElementType.SECTION].extension(newer) is None
