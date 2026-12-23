"""Model construction from parser output (plan P-02 for new uploads): units, regions, elements through the bundles,
structural relations, EvidenceCoverage and the overview; same input → same ElementIds."""
import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
from indexer.contract.documents import DocumentFormat
from indexer.contract.enums import ElementType, FigureClass, RegionStatus, RelationType
from indexer.contract.source_units import EvidenceKind, SourceUnitKind
from indexer.element_types.identity import source_unit_id
from indexer.ingestion.model_build import BuildOptions, build_model, lineage_between
from indexer.ingestion.parser_output import ParserOutput, UnitSpec
from indexer.ingestion.routes.layout import _Drawn

FIXTURES = Path(__file__).parent / "fixtures"
OPTIONS = BuildOptions(generation=1, attempt_id="a1")


def box(x0, y0, x1, y1):
    return [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}]


def upstage(element_id, page, category, text, html=None, coordinates=None, **extra):
    return {"id": element_id, "page": page, "category": category,
            "content": {"html": html if html is not None else f"<p>{text}</p>", "text": text},
            **({"coordinates": coordinates} if coordinates else {}), **extra}


def pdf_elements():
    headings = json.loads((FIXTURES / "poc_page_headings.json").read_text(encoding="utf-8"))
    table = (FIXTURES / "poc_q14_table.html").read_text(encoding="utf-8")
    return [*headings,
            upstage(900, 9, "paragraph", "본문 문단", coordinates=box(0.1, 0.1, 0.9, 0.15)),
            upstage(901, 9, "caption", "표 1 사업 예산", coordinates=box(0.1, 0.18, 0.5, 0.2)),
            upstage(902, 9, "table", "", html=table, coordinates=box(0.1, 0.2, 0.9, 0.6)),
            upstage(903, 9, "chart", "매출 추이", html="<figure><img alt='매출 추이'/></figure>",
                    coordinates=box(0.1, 0.65, 0.9, 0.9)),
            upstage(904, 9, "figure", "", html="<figure></figure>", _image_suppressed=True,
                    coordinates=box(0.0, 0.95, 0.1, 1.0))]


def pdf(elements=None, **changes):
    return ParserOutput(**{"document_id": "d1", "format": "pdf", "provider": "upstage",
                           "elements": pdf_elements() if elements is None else elements, "page_count": 14,
                           "failed_pages": frozenset({14})} | changes)


def by_text(build, text):
    return next(element for element in build.elements if element.text.startswith(text))


def test_same_parser_output_gives_same_ids_and_regions():
    first, second = build_model(pdf(), OPTIONS), build_model(pdf(), OPTIONS)
    assert [e.element_id for e in first.elements] == [e.element_id for e in second.elements]
    assert [r.region_key for r in first.regions] == [r.region_key for r in second.regions]
    assert first.overview == second.overview and first.evidence_coverage == second.evidence_coverage
    assert len({e.element_id for e in first.elements}) == len(first.elements)


def test_ids_survive_unrelated_insertions_and_regeneration():
    base = build_model(pdf(), OPTIONS)
    elements = pdf_elements()
    elements.insert(0, upstage(1, 1, "paragraph", "새로 인식된 문단", coordinates=box(0.1, 0.5, 0.9, 0.55)))
    changed = build_model(pdf(elements), BuildOptions(generation=2, attempt_id="a2"))
    before = {e.text: e.element_id for e in base.elements}
    after = {e.text: e.element_id for e in changed.elements}
    assert all(after[text] == element_id for text, element_id in before.items())
    lineage = lineage_between("d1", 1, list(before.values()), 2, list(after.values()))
    kinds = [mapping.kind for mapping in lineage.mappings]
    assert kinds.count("same") == len(before) and kinds.count("added") == 1 and "removed" not in kinds


def test_units_regions_and_first_pass_quality():
    build = build_model(pdf(), OPTIONS)
    assert [unit.ordinal for unit in build.source_units] == list(range(1, 15))  # complete page list
    assert all(unit.source_layer == "image" for unit in build.source_units)
    excluded = [region for region in build.regions if region.status == RegionStatus.EXCLUDED]
    assert len(excluded) == 1 and not any(element.region_ids == [excluded[0].region_id]
                                          for element in build.elements)
    parsed = [region for region in build.regions if region.status != RegionStatus.EXCLUDED]
    assert all(region.status == RegionStatus.DEGRADED and region.verified_properties == [] for region in parsed)
    assert {element.quality_status for element in build.elements} == {"degraded"}
    assert all(element.provenance.origin == "parser" and element.provenance.route == "layout_analysis"
               for element in build.elements)
    chart = next(region for region in build.regions if region.content_subtype == "chart")
    assert chart.figure_class == FigureClass.CHART and EvidenceKind.CHART_VALUE in chart.evidence_kinds
    assert by_text(build, "매출 추이").element_type == ElementType.FIGURE and by_text(build, "매출").extension is None


def test_sections_outline_and_parents():
    build = build_model(pdf(), OPTIONS)
    sections = [e for e in build.elements if e.element_type == ElementType.SECTION]
    assert build.overview.outline == [e.element_id for e in sections if e.parent_element_id is None]
    chapter = by_text(build, "II 교육혁신")  # unique top-of-page chapter header promoted to a section
    child = by_text(build, "1.4 대학의")
    assert child.parent_element_id == chapter.element_id and chapter.extension.data["level"] == 1
    paragraph = by_text(build, "본문 문단")
    assert paragraph.parent_element_id in {e.element_id for e in sections}
    siblings = [e for e in build.elements if e.parent_element_id == paragraph.parent_element_id]
    assert [e.order for e in siblings] == list(range(len(siblings)))
    assert build.overview.title == sections[0].text


def test_caption_relation_and_table_extension():
    build = build_model(pdf(), OPTIONS)
    table, caption = by_text(build, "지속적 의견수렴"), by_text(build, "표 1 사업 예산")
    assert caption.text_role == "caption" and table.extension.data["caption_element_id"] == caption.element_id
    [relation] = [r for r in build.relations if r.relation_type == RelationType.CAPTION_OF]
    assert relation.source.element_ref.element_id == caption.element_id
    assert relation.target.element_ref.element_id == table.element_id
    assert relation.provenance.origin == "inferred" and relation.layer == "structural"


def test_table_continuation_across_pages():
    table = "<table><tr><th>항목</th><th>금액</th></tr><tr><td>A</td><td>1</td></tr></table>"
    elements = [upstage(1, 1, "heading1", "1. 예산", html="<h1>1. 예산</h1>"),
                upstage(2, 1, "caption", "표 3 예산", coordinates=box(0.1, 0.1, 0.4, 0.12)),
                upstage(3, 1, "table", "", html=table, coordinates=box(0.1, 0.2, 0.9, 0.9)),
                upstage(4, 2, "caption", "표 3 예산 (계속)", coordinates=box(0.1, 0.05, 0.4, 0.07)),
                upstage(5, 2, "table", "", html=table.replace("A", "B"), coordinates=box(0.1, 0.1, 0.9, 0.5))]
    build = build_model(pdf(elements, page_count=2, failed_pages=frozenset()), OPTIONS)
    [continues] = [r for r in build.relations if r.relation_type == RelationType.CONTINUES]
    tables = [e for e in build.elements if e.element_type == ElementType.TABLE]
    assert continues.source.element_ref.element_id == tables[1].element_id
    assert continues.target.element_ref.element_id == tables[0].element_id
    assert all("page_split" in table.extension.data["traits"] for table in tables)
    assert build.overview.capabilities.table_trait_counts["page_split"] == 2


def coverage(build, page, kind):
    unit = source_unit_id("d1", "page", page)
    return next(item for item in build.evidence_coverage[unit] if item.evidence_kind == kind)


def test_evidence_coverage_by_unit_and_kind():
    build = build_model(pdf(), OPTIONS)
    failed = coverage(build, 14, EvidenceKind.BODY_TEXT)
    assert failed.may_contain == "unknown" and failed.extracted.reasons == ["failed"]
    assert failed.extracted.unconfirmed_ranges[0].source_unit_ids == [source_unit_id("d1", "page", 14)]
    table_value = coverage(build, 9, EvidenceKind.TABLE_VALUE)
    assert table_value.may_contain == "yes" and table_value.extracted.state == "complete"
    assert table_value.validated.state == "unknown" and table_value.validated.reasons == ["degraded_property"]
    assert table_value.unverified_properties == ["cell_values"]
    chart = coverage(build, 9, EvidenceKind.CHART_VALUE)
    assert chart.may_contain == "yes" and chart.extracted.reasons == ["deferred"]
    no_table = coverage(build, 1, EvidenceKind.TABLE_VALUE)  # nothing detected: never "no"
    assert no_table.may_contain == "unknown" and no_table.extracted.state == "complete"
    form = coverage(build, 1, EvidenceKind.FORM_VALUE)
    assert form.extracted.reasons == ["not_classified"]
    assert all(item.generation == 1 and item.indexed == [] for items in build.evidence_coverage.values()
               for item in items)
    unit = next(unit for unit in build.source_units if unit.ordinal == 9)
    assert unit.evidence_coverage == build.evidence_coverage[unit.source_unit_id]


def test_overview_capabilities_and_model_version():
    build = build_model(pdf(), OPTIONS)
    capabilities = build.overview.capabilities
    assert capabilities.element_counts["table"] == {"degraded": 1}
    assert capabilities.operations["enumerate"].state == "available"
    assert capabilities.operations["aggregate"].state == "unavailable"
    assert capabilities.entity_index.state == "unavailable" and capabilities.relation_layers == ["structural"]
    assert [item.model_dump() for item in capabilities.source_units] == [{"unit_kind": "page", "count": 14}]
    assert build.overview.summary is None and build.overview.issuer is None
    assert set(build.model_version.extensions) == {ElementType.SECTION, ElementType.TABLE}


def native(element_id, category, text, location, html=""):
    return {"id": element_id, "page": None, "category": category, "content": {"text": text, "html": html},
            "source_location": location, "_origin": "native_extraction"}


def test_native_docx_is_source_structure_and_accepted():
    elements = [native(0, "heading", "개요", {"kind": "docx_block", "block": 1}, "<h1>개요</h1>"),
                native(1, "paragraph", "본문입니다.", {"kind": "docx_block", "block": 2}),
                native(2, "table", "", {"kind": "docx_block", "block": 3},
                       "<table><tr><td>a</td><td>b</td></tr></table>")]
    output = ParserOutput(document_id="d2", format="docx", provider="native", elements=elements)
    build = build_model(output, OPTIONS)
    assert [unit.unit_kind for unit in build.source_units] == ["whole_file"]
    assert all(region.status == RegionStatus.ACCEPTED for region in build.regions)
    table_region = next(region for region in build.regions if region.content_type == "table")
    assert "cell_values" in table_region.verified_properties and "table_kind" in table_region.unverified_properties
    assert {element.quality_status for element in build.elements} == {"accepted"}
    assert all(element.provenance.origin == "source" for element in build.elements)
    unit_id = build.source_units[0].source_unit_id
    body = next(item for item in build.evidence_coverage[unit_id] if item.evidence_kind == EvidenceKind.BODY_TEXT)
    assert body.validated.state == "complete"
    assert by_text_in(build, "본문").parent_element_id == by_text_in(build, "개요").element_id


def by_text_in(build, text):
    return next(element for element in build.elements if element.text.startswith(text))


def test_xlsx_sheets_ranges_and_unit_list():
    elements = [native(0, "heading", "매출", None, "<h1>매출</h1>"),
                native(1, "table", "", {"kind": "xlsx_range", "sheet": "매출", "start": "A1", "end": "B2"},
                       "<table><tr><th>월</th><th>금액</th></tr><tr><td>1</td><td>10</td></tr></table>"),
                native(2, "paragraph", "메모", {"kind": "xlsx_cell", "sheet": "비고", "cell": "C3"})]
    units = [UnitSpec("sheet", 1, "매출"), UnitSpec("sheet", 2, "비고"), UnitSpec("sheet", 3, "빈 시트")]
    output = ParserOutput(document_id="d3", format="xlsx", provider="native", elements=elements, units=units)
    build = build_model(output, OPTIONS)
    assert [unit.label for unit in build.source_units] == ["매출", "비고", "빈 시트"]
    table = next(element for element in build.elements if element.element_type == ElementType.TABLE)
    [location] = table.source_locations
    assert (location.sheet_name, location.a1_range, location.unit_kind) == ("매출", "A1:B2", "sheet")
    heading = next(element for element in build.elements if element.element_type == ElementType.SECTION)
    assert heading.source_locations[0].source_unit_id == location.source_unit_id  # placed with the next element
    empty = source_unit_id("d3", "sheet", 3)
    assert all(item.may_contain == "unknown" for item in build.evidence_coverage[empty])
    with pytest.raises(ValueError):  # a block on a unit the pre-inspection list does not have
        build_model(ParserOutput(document_id="d3", format="xlsx", provider="native", elements=elements,
                                 units=units[:1]), OPTIONS)


def test_paddle_pixel_boxes_are_normalized():
    element = {"id": 1, "page": 1, "category": "paragraph", "content": {"text": "문단", "html": ""},
               "coordinates": [100, 200, 500, 400], "_provider": "paddle_vl", "_page_width": 1000,
               "_page_height": 2000}
    output = ParserOutput(document_id="d4", format="pdf", provider="paddle_vl", elements=[element], page_count=1)
    [built] = build_model(output, OPTIONS).elements
    bbox = built.source_locations[0].bbox
    assert (bbox.x0, bbox.y0, bbox.x1, bbox.y1) == (0.1, 0.1, 0.5, 0.2)


def test_parser_output_is_not_mutated_and_a_failed_page_is_reported():
    elements = pdf_elements()
    snapshot = copy.deepcopy(elements)
    build = build_model(pdf(elements), OPTIONS)
    assert elements == snapshot
    assert coverage(build, 14, EvidenceKind.BODY_TEXT).extracted.reasons == ["failed"]


def test_footnotes_are_linked_to_their_table_by_structure_only():
    """Footnotes right after a table are its notes; a page footnote is a table's only when it opens with a mark
    that ends a cell of exactly one table of the page. Others stay unlinked."""
    first = "<table><tr><th>구분</th><th>금액</th></tr><tr><td>A</td><td>10*</td></tr></table>"
    second = "<table><tr><th>구분</th><th>인원</th></tr><tr><td>B</td><td>3주1)</td></tr><tr><td>C</td><td>4</td></tr></table>"
    elements = [upstage(1, 1, "heading1", "1. 현황", html="<h1>1. 현황</h1>"),
                upstage(2, 1, "table", "", html=first, coordinates=box(0.1, 0.1, 0.9, 0.3)),
                upstage(3, 1, "footnote", "* 잠정치", coordinates=box(0.1, 0.31, 0.9, 0.33)),
                upstage(4, 1, "footnote", "자료: 내부 집계", coordinates=box(0.1, 0.34, 0.9, 0.36)),
                upstage(5, 1, "paragraph", "본문 문단", coordinates=box(0.1, 0.4, 0.9, 0.45)),
                upstage(6, 1, "table", "", html=second, coordinates=box(0.1, 0.5, 0.9, 0.7)),
                upstage(7, 1, "paragraph", "다른 문단", coordinates=box(0.1, 0.72, 0.9, 0.75)),
                upstage(8, 1, "footnote", "주1) 휴직자 제외", coordinates=box(0.1, 0.9, 0.9, 0.92)),
                upstage(9, 1, "footnote", "1) 어느 표에도 없는 표시", coordinates=box(0.1, 0.93, 0.9, 0.95))]
    build = build_model(pdf(elements, page_count=1, failed_pages=frozenset()), OPTIONS)
    tables = [e for e in build.elements if e.element_type == ElementType.TABLE]
    links = {by_id.text: target for relation in build.relations if relation.relation_type == RelationType.FOOTNOTE_OF
             for by_id in [next(e for e in build.elements if e.element_id == relation.source.element_ref.element_id)]
             for target in [relation.target.element_ref.element_id]}
    assert links == {"* 잠정치": tables[0].element_id, "자료: 내부 집계": tables[0].element_id,
                     "주1) 휴직자 제외": tables[1].element_id}
    assert all(relation.layer == "structural" for relation in build.relations
               if relation.relation_type == RelationType.FOOTNOTE_OF)


class _Models:
    """The reads `tools.query.context_elements` makes, over one build."""

    def __init__(self, build):
        self.build = build

    def get_element(self, document_id, generation, element_id):
        return next((e for e in self.build.elements if e.element_id == element_id), None)

    def list_relations(self, document_id, generation):
        return self.build.relations

    def list_elements(self, document_id, generation, *, element_type=None, parent_element_id="unset",
                      source_unit_id=None, limit=100):
        from types import SimpleNamespace
        found = [e for e in self.build.elements
                 if (element_type is None or e.element_type == element_type)
                 and (parent_element_id == "unset" or e.parent_element_id == parent_element_id)
                 and (source_unit_id is None or e.source_locations[0].source_unit_id == source_unit_id)]
        return SimpleNamespace(items=sorted(found, key=lambda e: (e.parent_element_id or "", e.order, e.element_id)))


def test_a_table_context_holds_its_linked_footnotes_and_the_page_footnotes_as_reference():
    from indexer.tools.query import context_elements
    table_html = "<table><tr><th>구분</th><th>금액</th></tr><tr><td>A</td><td>10*</td></tr></table>"
    elements = [upstage(1, 1, "heading1", "1. 현황", html="<h1>1. 현황</h1>"),
                upstage(2, 1, "paragraph", "(단위: 억원)", coordinates=box(0.1, 0.05, 0.9, 0.08)),
                upstage(3, 1, "table", "", html=table_html, coordinates=box(0.1, 0.1, 0.9, 0.3)),
                upstage(4, 1, "footnote", "* 잠정치", coordinates=box(0.1, 0.31, 0.9, 0.33)),
                upstage(5, 1, "paragraph", "본문 하나", coordinates=box(0.1, 0.4, 0.9, 0.45)),
                upstage(6, 1, "paragraph", "본문 둘", coordinates=box(0.1, 0.5, 0.9, 0.55)),
                upstage(7, 1, "paragraph", "본문 셋", coordinates=box(0.1, 0.6, 0.9, 0.65)),
                upstage(8, 1, "footnote", "자료: 통계청", coordinates=box(0.1, 0.9, 0.9, 0.92))]
    build = build_model(pdf(elements, page_count=1, failed_pages=frozenset()), OPTIONS)
    [table] = [e for e in build.elements if e.element_type == ElementType.TABLE]
    found = [(group, text.to_contract()) for group, text, _ in context_elements(_Models(build), table, None)]
    assert found == [("linked", {"text": "* 잠정치", "relation": "footnote_of"}),
                     ("nearby", {"text": "(단위: 억원)", "position": "before"}),
                     ("nearby", {"text": "본문 하나", "position": "after"}),
                     ("nearby", {"text": "자료: 통계청", "position": "same_unit"})]


def test_a_negative_or_a_code_in_parentheses_is_not_a_footnote_mark():
    table = ("<table><tr><th>구분</th><th>손익</th></tr><tr><td>A</td><td>(12.5)</td></tr>"
             "<tr><td>B(1)</td><td>3.1)</td></tr></table>")
    elements = [upstage(1, 1, "heading1", "1. 손익", html="<h1>1. 손익</h1>"),
                upstage(2, 1, "table", "", html=table, coordinates=box(0.1, 0.1, 0.9, 0.3)),
                upstage(3, 1, "paragraph", "본문", coordinates=box(0.1, 0.4, 0.9, 0.45)),
                upstage(4, 1, "footnote", "5) 다른 각주", coordinates=box(0.1, 0.9, 0.9, 0.92)),
                upstage(5, 1, "footnote", "1) 또 다른 각주", coordinates=box(0.1, 0.93, 0.9, 0.95))]
    build = build_model(pdf(elements, page_count=1, failed_pages=frozenset()), OPTIONS)
    assert not [r for r in build.relations if r.relation_type == RelationType.FOOTNOTE_OF]


def test_the_context_of_a_split_table_holds_the_footnotes_of_every_part():
    from indexer.tools.query import context_elements
    table = "<table><tr><th>항목</th><th>금액</th></tr><tr><td>A</td><td>1</td></tr></table>"
    marked = "<table><tr><th>항목</th><th>금액</th></tr><tr><td>B</td><td>2*</td></tr></table>"
    elements = [upstage(1, 1, "heading1", "1. 예산", html="<h1>1. 예산</h1>"),
                upstage(2, 1, "caption", "표 3 예산", coordinates=box(0.1, 0.1, 0.4, 0.12)),
                upstage(3, 1, "table", "", html=table, coordinates=box(0.1, 0.2, 0.9, 0.9)),
                upstage(4, 2, "caption", "표 3 예산 (계속)", coordinates=box(0.1, 0.05, 0.4, 0.07)),
                upstage(5, 2, "table", "", html=marked, coordinates=box(0.1, 0.1, 0.9, 0.5)),
                upstage(6, 2, "footnote", "* 잠정치", coordinates=box(0.1, 0.51, 0.9, 0.53)),
                upstage(7, 2, "footnote", "자료: 내부", coordinates=box(0.1, 0.9, 0.9, 0.92))]
    build = build_model(pdf(elements, page_count=2, failed_pages=frozenset()), OPTIONS)
    first = next(e for e in build.elements if e.element_type == ElementType.TABLE)
    found = [(group, text.to_contract()) for group, text, _ in context_elements(_Models(build), first, None)]
    assert ("linked", {"text": "* 잠정치", "relation": "footnote_of"}) in found
    assert ("linked", {"text": "자료: 내부", "relation": "footnote_of"}) in found


@pytest.mark.parametrize("read,failed,incomplete", [(True, False, False), (False, False, False),
                                                    (False, True, False), (True, False, True)])
def test_a_kind_is_absent_only_from_a_page_a_layout_parser_read_whole(read, failed, incomplete):
    """#77: a normal answer without a table is a page without one; a page nothing looked at for tables is not."""
    output = pdf([] if failed else [upstage(1, 1, "paragraph", "본문")], page_count=1,
                 failed_pages=frozenset({1} if failed else ()))
    output = replace(output, layout_pages=frozenset({1} if read else ()),
                     incomplete_pages=frozenset({1} if incomplete else ()))
    build = build_model(output, OPTIONS)
    [table] = [item for item in build.evidence_coverage[build.source_units[0].source_unit_id]
               if item.evidence_kind == "table_value"]
    assert (table.validated.state == "complete") == (read and not incomplete)


@pytest.mark.parametrize("outcome,text_only,searched", [("read", False, True), ("read", True, False),
                                                        ("failed", False, False), ("deferred", False, False)])
def test_a_table_in_a_picture_of_a_native_document_is_absent_only_after_a_layout_read(outcome, text_only, searched):
    """#77: the structure of a DOCX shows its own tables, not one drawn in a picture."""
    picture = {"category": "image", "page": None, "content": {"text": "", "html": ""}, "_asset_id": "a1",
               "_origin": "native_image"}
    result = {"provider": "fake", "text_only": text_only,
              "elements": [{"category": "paragraph", "page": 1, "content": {"text": "그림 속 글", "html": ""}}]}
    elements = _Drawn(picture, "image-1", outcome, result if outcome == "read" else None).elements(page_lost=False)
    body = {"category": "paragraph", "page": None, "content": {"text": "본문", "html": ""}, "_origin": "source"}
    output = ParserOutput("d1", DocumentFormat.DOCX, "native_docx", [body, *elements],
                          units=[UnitSpec(SourceUnitKind.WHOLE_FILE, 1, None, None)])
    build = build_model(output, OPTIONS)
    tables = [item for item in build.evidence_coverage[build.source_units[0].source_unit_id]
              if item.evidence_kind in ("table_value", "table_structure")]
    assert [item.extracted.state == item.validated.state == "complete" for item in tables] == [searched] * 2


@pytest.mark.parametrize("outcome,text_only", [("read", False), ("read", True), ("failed", False), ("deferred", False)])
def test_a_text_layer_page_whose_pictures_alone_were_read_has_no_confirmed_absence(outcome, text_only):
    """#77: whatever the OCR of a picture came to, nothing looked at the page's own text for tables."""
    picture = {"category": "image", "page": 1, "content": {"text": "", "html": ""}, "coordinates": box(.1, .5, .3, .7),
               "_asset_id": "a1", "_origin": "native_image"}
    result = {"provider": "fake", "text_only": text_only, "elements": []}
    elements = _Drawn(picture, "p1-i1", outcome, result if outcome == "read" else None).elements(page_lost=False)
    body = {**upstage(1, 1, "paragraph", "본문"), "_origin": "pdf_text_layer"}
    build = build_model(pdf([body, *elements], page_count=1, failed_pages=frozenset()), OPTIONS)
    tables = [item for item in build.evidence_coverage[build.source_units[0].source_unit_id]
              if item.evidence_kind in ("table_value", "table_structure")]
    assert [item.validated.state == "complete" for item in tables] == [False, False]
