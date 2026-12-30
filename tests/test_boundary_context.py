"""Boundary context of search hits (contract 5.4): body text across a page or figure boundary is given along where
the reading did not say where the paragraph ends, and nowhere else."""
from types import SimpleNamespace

import httpx
import pytest
from indexer.contract.enums import ElementType, ParagraphBounds, TextRole
from indexer.contract.model import Element
from indexer.contract.values import ElementPurpose
from indexer.element_types.boundaries import neighbour, unread_pages
from indexer.ingestion.model_build import BuildOptions, build_model
from indexer.ingestion.parser_output import ParserOutput
from indexer.ingestion.routes.pdf_pages import read_pdf
from indexer.parsing.paddle_vl_adapter import PaddleVLParser
from indexer.parsing.visual import figure_reading
from indexer.search import service as search_service
from indexer.search.boundary import CONTEXT_CHARS, RESPONSE_CHARS, with_boundary_context
from indexer.tools.executor import _filtered_output
from indexer.tools.search import boundary_items, provided_output

from tests.support.agent import agent_world, ask, goal
from tests.support.contract_suite import implementations
from tests.support.ingestion import memory_world, pdf_bytes
from tests.test_tools import Runner

world = implementations(memory=lambda request: agent_world(request, "memory"),
                        postgres=lambda request: agent_world(request, "postgres"))

FIRST = "The early morning light"
SECOND = "spilled across the quiet harbor, turning every boat into a silhouette of gold"


def element(number: int, page: int | None, kind="body", text="", bounds=ParagraphBounds.UNSTATED, parent=None) -> Element:
    """`kind`: a text role, `figure`, `table`, `section` or `notice`."""
    structural = {"figure": ElementType.FIGURE, "table": ElementType.TABLE, "section": ElementType.SECTION}
    element_type = structural.get(kind, ElementType.TEXT)
    role = None if kind in structural else TextRole.BODY if kind == "notice" else TextRole(kind)
    location = {"document_id": "doc_1", "source_unit_id": f"unit_{page}", "unit_kind": "page"}
    if page:
        location["page_number"] = page
    return Element.model_validate({
        "element_id": f"el_{number}", "document_id": "doc_1", "generation": 1, "element_type": element_type,
        "text_role": role, "paragraph_bounds": bounds if element_type == ElementType.TEXT else None,
        "parent_element_id": parent, "order": number, "text": text or f"text {number}", "source_locations": [location],
        "region_ids": [], "provenance": {"origin": "inferred", "confidence": None}, "quality_status": "accepted",
        "purpose": ElementPurpose.NOTICE if kind == "notice" else ElementPurpose.CONTENT})


def sequence(*items) -> list[Element]:
    return [element(number, page, kind) for number, (page, kind) in enumerate(items)]


@pytest.mark.parametrize(("items", "joined"), [
    ([(1, "body"), (2, "body")], True),
    ([(1, "body"), (2, "figure"), (2, "body")], True),
    ([(1, "body"), (1, "figure"), (2, "body")], True),
    ([(1, "body"), (1, "figure"), (1, "body")], True),
    ([(1, "body"), (2, "figure"), (3, "body")], True),          # every page between was read
    ([(1, "body"), (1, "footer"), (1, "page_number"), (2, "header"), (2, "figure"), (2, "caption"), (2, "body")], True),
    ([(1, "body"), (1, "body")], False),                        # one page, nothing between: not a boundary
    ([(1, "body"), (3, "body")], False),                        # a page between was not read
    ([(1, "body"), (3, "figure"), (3, "body")], False),
    ([(2, "body"), (1, "body")], False),                        # pages out of order
    ([(None, "body"), (2, "body")], False),
    ([(1, "body"), (None, "body")], False),
    ([(1, "body"), (2, "section"), (2, "body")], False),
    ([(1, "body"), (2, "table"), (2, "body")], False),
    ([(1, "body"), (2, "list_item"), (2, "body")], False),
    ([(1, "body"), (1, "footnote"), (2, "body")], False),
    ([(1, "body"), (2, "notice"), (2, "body")], False),
    ([(1, "body"), (2, "other"), (2, "body")], False),
    ([(1, "table_of_contents"), (2, "body")], False),
])
def test_which_elements_are_across_a_boundary(items, joined):
    elements = sequence(*items)
    before, after = neighbour(elements, elements[-1], -1), neighbour(elements, elements[0], 1)
    assert (before is elements[0]) is joined and (after is elements[-1]) is joined


@pytest.mark.parametrize("stated", [0, 1])
def test_a_reading_that_states_paragraphs_gets_no_context(stated):
    elements = [element(0, 1), element(1, 2)]
    elements[stated] = element(stated, stated + 1, bounds=ParagraphBounds.STATED)
    assert neighbour(elements, elements[1], -1) is None and neighbour(elements, elements[0], 1) is None


def test_another_section_is_not_a_neighbour():
    elements = [element(0, 1, parent="el_a"), element(1, 2, parent="el_b")]
    assert neighbour(elements, elements[1], -1) is None


def _search(runner, value):
    return runner.call("search", {"mode": "exact_match", "limit": 5, "exact_conditions": [
        {"target": "text", "values": [value], "normalization": ["unicode_nfc"], "match": "token"}]})


def _publish(world, *pages, name="harbor.pdf"):
    world.parser.pages = dict(enumerate(pages, 1))
    world.upload(pdf_bytes(*pages), name=name)
    world.run()
    return Runner(world)


def test_a_sentence_split_over_two_pages_is_given_with_both_pages(world):
    runner = _publish(world, FIRST, SECOND)
    executed = _search(runner, "harbor")
    [hit] = executed.result.output["hits"]["items"]
    [context] = hit["boundary_context"]
    assert (context["side"], context["excerpt"], context["truncated"]) == ("before", FIRST, False)
    assert context["source_locations"][0]["page_number"] == 1
    assert context["element_ref"]["range"] == {"kind": "char_span", "char_span": {"start": 0, "end": len(FIRST)}}
    found, given = executed.items
    assert given.evidence.excerpt == FIRST and not given.context_only  # the model judges it: it can be cited
    assert given.evidence.element_ref.to_contract() == context["element_ref"]
    assert given.content["relation"] == "검색 일치 아님, 연결 미확인" and found.evidence.excerpt == SECOND
    # the exact match counts the hit alone
    assert executed.result.output["exact_coverage"]["matched_element_count"] == 1

    # what is not provided leaves no text behind
    stripped = _filtered_output("search", executed.result.output, [found])
    assert stripped["hits"]["items"][0]["boundary_context"] == []


def test_a_neighbour_that_is_itself_a_hit_gets_no_second_item(world):
    runner = _publish(world, "harbor light", "harbor gold")
    executed = _search(runner, "harbor")
    assert len(executed.items) == len(executed.result.output["hits"]["items"]) == 2


def test_the_page_range_bounds_the_context(world):
    runner = _publish(world, FIRST, SECOND)
    executed = runner.call("search", {"mode": "exact_match", "limit": 5, "filter": {
        "page_range": {"start": 2, "end": 2}}, "exact_conditions": [
        {"target": "text", "values": ["harbor"], "normalization": ["unicode_nfc"], "match": "token"}]})
    [hit] = executed.result.output["hits"]["items"]
    assert not hit.get("boundary_context") and len(executed.items) == 1


def test_context_is_cut_per_neighbour_and_dropped_whole_over_the_response_limit(world):
    pages = [f"page{number} " + "word " * 300 for number in range(1, 14)]
    elements = [element(number, number + 1, text=text) for number, text in enumerate(pages)]
    runner = _publish(world, FIRST, SECOND)
    [hit] = _search(runner, "harbor").result.output["hits"]["items"]
    from indexer.contract.search import SearchHit
    hits = [SearchHit.model_validate({**{key: value for key, value in hit.items() if key != "boundary_context"},
                                      "element_ref": {"document_id": "doc_1", "generation": 1,
                                                      "element_id": item.element_id, "element_type": "text"}})
            for item in elements]
    by_id = {item.element_id: item for item in elements}
    given = with_boundary_context(hits, lambda *key: by_id[key[2]], lambda *_: elements, lambda *_: True)
    contexts = [context for item in given for context in item.boundary_context or ()]
    assert all(len(context.excerpt) == CONTEXT_CHARS and context.truncated for context in contexts)
    assert sum(len(context.excerpt) for context in contexts) == RESPONSE_CHARS
    assert [context.side for context in given[1].boundary_context] == ["before", "after"]
    assert given[1].boundary_context[0].excerpt == pages[0][-CONTEXT_CHARS:]
    assert given[1].boundary_context[1].excerpt == pages[2][:CONTEXT_CHARS]
    assert given[-1].boundary_context_omitted and not given[-1].boundary_context


# --- what each reading declares (the real model build) ------------------------------------------------------


def _built(*raw):
    """Elements of parser output `raw`: (page, category, text) or (page, category, text, extra)."""
    elements = [{"page": page, "category": category, "content": {"text": text, "html": ""}, **(extra[0] if extra else {})}
                for page, category, text, *extra in raw]
    output = ParserOutput(document_id="doc_1", format="pdf", provider="paddle_vl", elements=elements,
                          page_count=max(item["page"] for item in elements))
    built = build_model(output, BuildOptions(generation=1, attempt_id="att_1")).elements
    return built, {element.text: element for element in built}


def _read_in_picture(page: int, category: str, text: str, *, whole_page: bool):
    [item] = figure_reading([{"category": category, "content": {"text": text, "html": ""}}], visual_id="v", asset_id="a",
                            place=lambda _: {"page": page}, page=whole_page)
    return item


def test_text_read_inside_a_figure_is_not_offered_as_the_continuation():
    label = _read_in_picture(2, "paragraph", "north pier", whole_page=False)
    elements, by_text = _built((1, "paragraph", FIRST), (2, "figure", ""),
                               (2, label["category"], label["content"]["text"], label), (2, "paragraph", SECOND))
    assert neighbour(elements, by_text[FIRST], 1) is None and neighbour(elements, by_text[SECOND], -1) is None


def test_a_heading_read_from_a_scanned_page_is_not_offered_as_the_continuation():
    body, title = (_read_in_picture(1, "paragraph", FIRST, whole_page=True),
                   _read_in_picture(2, "heading", "2. Harbor methods", whole_page=True))
    elements, by_text = _built((1, "paragraph", FIRST, body), (2, "paragraph", "2. Harbor methods", title))
    assert neighbour(elements, by_text[FIRST], 1) is None


def test_a_scanned_page_read_as_one_picture_is_the_page_s_own_text():
    first, second = (_read_in_picture(1, "paragraph", FIRST, whole_page=True),
                     _read_in_picture(2, "paragraph", SECOND, whole_page=True))
    elements, by_text = _built((1, "paragraph", FIRST, first), (2, "paragraph", SECOND, second))
    assert neighbour(elements, by_text[SECOND], -1) is by_text[FIRST]


def test_a_figure_without_text_in_a_scanned_page_still_divides_its_text():
    parsed = [{"category": category, "content": {"text": text, "html": ""}}
              for category, text in (("paragraph", FIRST), ("figure", ""), ("paragraph", SECOND))]
    readings = figure_reading(parsed, visual_id="v", asset_id="a", place=lambda _: {"page": 1}, page=True)
    elements, by_text = _built(*[(1, item["category"], item["content"]["text"], item) for item in readings])
    assert neighbour(elements, by_text[SECOND], -1) is by_text[FIRST]


def test_a_line_the_parser_left_out_has_no_known_place(request):
    world = memory_world(request)
    world.parser.pages = {1: FIRST, 2: SECOND}  # the parser's answer lacks page 1's header
    document_id = world.upload(pdf_bytes(f"{FIRST}) Tj 0 -20 Td (ACME ANNUAL REPORT", SECOND), name="p.pdf").document_id
    world.run()
    elements = world.stores.models.list_elements(document_id, 1).items
    by_text = {element.text: element for element in elements}
    assert by_text["ACME ANNUAL REPORT"].paragraph_bounds is None
    # something stands between the two whose place is unknown: neither side is given
    assert neighbour(elements, by_text[SECOND], -1) is None and neighbour(elements, by_text[FIRST], 1) is None


@pytest.mark.parametrize(("label", "category"), [("figure_title", "caption"), ("header_image", "page_header"),
                                                 ("footer_image", "page_footer")])
def test_a_caption_or_furniture_of_paddle_vl_is_passed(label, category, tmp_path):
    block = {"block_label": label, "block_content": "Figure 1. Boats"}
    answer = {"errorCode": 0, "result": {"layoutParsingResults": [{"prunedResult": {"parsing_res_list": [block]}}]}}
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=answer)))
    config = SimpleNamespace(base_url="http://parser", api_key=None, options={}, sync_timeout=30)
    (tmp_path / "p.pdf").write_bytes(pdf_bytes("x"))
    request = SimpleNamespace(format="pdf", dpi=None, ocr="auto", path=tmp_path / "p.pdf", page_count=1,
                              before_send=lambda: None, timeout_seconds=None, progress=None)
    [item] = PaddleVLParser(config, client).parse(request).elements
    assert item["category"] == category


def test_the_model_is_told_the_context_is_no_match(world, monkeypatch):
    _publish(world, "The early morning light", "spilled across the quiet harbor")
    attach = search_service.with_boundary_context  # only page 2 matches: page 1 then comes as its context
    monkeypatch.setattr(search_service, "with_boundary_context",
                        lambda hits, *rest: attach([hit for hit in hits if "harbor" in hit.excerpt], *rest))
    world.llm.analysis = {"goals": [goal("harbor", terms="harbor")]}
    world.llm.proposals = lambda user: []
    ask(world, "harbor")
    shown = [item for kind, user in world.llm.calls for item in user.get("candidates", ())]
    marked = [item for item in shown if item.get("boundary")]
    assert marked and all(item["boundary"]["relation"] == "검색 일치 아님, 연결 미확인" for item in marked)
    assert all("early morning" in item["text"] for item in marked)


# --- established ends and unread pages ----------------------------------------------------------------------


def test_an_unread_page_between_is_not_passed_even_with_a_figure_on_it():
    elements, by_text = _built((1, "paragraph", FIRST), (2, "figure", ""), (3, "paragraph", SECOND))
    assert neighbour(elements, by_text[FIRST], 1) is by_text[SECOND]
    assert neighbour(elements, by_text[FIRST], 1, frozenset({2})) is None


def test_a_page_the_parser_failed_is_known_to_search_as_unread():
    elements = [{"page": page, "category": category, "content": {"text": text, "html": ""}}
                for page, category, text in ((1, "paragraph", FIRST), (2, "figure", ""), (3, "paragraph", SECOND))]
    built = build_model(ParserOutput(document_id="doc_1", format="pdf", provider="paddle_vl", elements=elements,
                                     page_count=3, failed_pages=frozenset({2})),
                        BuildOptions(generation=1, attempt_id="att_1"))
    unread = unread_pages(built.source_units, built.evidence_coverage)
    assert unread == {2}
    by_text = {element.text: element for element in built.elements}
    assert neighbour(built.elements, by_text[FIRST], 1, unread) is None


def test_shown_and_invisible_text_of_one_page_are_given_no_order(tmp_path):
    (tmp_path / "p.pdf").write_bytes(pdf_bytes("ACME-001) Tj 3 Tr 0 -20 Td (hidden body text"))
    text = [element for element in read_pdf(tmp_path / "p.pdf")[0] if element["category"] == "paragraph"]
    assert len(text) == 2 and all(element["_no_flow"] for element in text)


@pytest.mark.parametrize(("excerpt", "given"), [("the start of the body 2026", True), (None, False)])
def test_a_neighbour_that_is_a_hit_is_given_unless_its_hit_already_shows_that_part(excerpt, given):
    """A hit's excerpt is taken where the search matched: it need not hold the end that meets the boundary."""
    end = "the end of the body"
    ref = SimpleNamespace(document_id="doc_1", generation=1, element_id="el_1",
                          range=SimpleNamespace(char_span=SimpleNamespace(start=0, end=len(end))))
    context = SimpleNamespace(element_ref=ref, excerpt=end, side="before", provenance=SimpleNamespace(confidence=None))
    hit = SimpleNamespace(element_ref=SimpleNamespace(element_id="el_2"), boundary_context=[context])
    shown = SimpleNamespace(evidence=SimpleNamespace(element_ref=ref), content={"excerpt": excerpt or end})
    asked = []
    models = SimpleNamespace(get_element=lambda *key: asked.append(key))
    boundary_items(models, None, SimpleNamespace(hits=SimpleNamespace(items=[hit])), [shown])
    assert bool(asked) is given


def test_boundary_context_of_a_hit_s_own_element_does_not_replace_what_the_hit_shows():
    ref = SimpleNamespace(element_ref=SimpleNamespace(document_id="doc_1", element_id="el_1"))
    items = [SimpleNamespace(evidence=ref, content={"excerpt": "where it matched"}),
             SimpleNamespace(evidence=ref, content={"excerpt": "the end", "context_of": "el_2"})]
    hit = {"element_ref": {"document_id": "doc_1", "element_id": "el_1"}}
    response = SimpleNamespace(to_contract=lambda: {"hits": {"items": [hit]}})
    assert provided_output(response, items)["hits"]["items"][0]["excerpt"] == "where it matched"
