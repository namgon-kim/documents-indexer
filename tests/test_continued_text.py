"""Text a review found to run on across a page boundary (3.16 `continues`): every path that searches it reads the run
as one text and cites each part where it stands."""
import pytest

from tests.support.contract_suite import implementations
from tests.support.ingestion import USER, context, pdf_bytes
from tests.support.search import exact, ranked, search_world
from tests.test_refinement import Reviewer

world = implementations(memory=lambda request: search_world(request, "memory"),
                        postgres=lambda request: search_world(request, "postgres"))


def _joined(w, first, second, joint="space"):
    Reviewer(w, lambda item: {"verdict": "continues", "value": joint} if item["kind"] == "page_boundary"
             else {"verdict": "undetermined"})
    document_id = w.upload(pdf_bytes(first, second), name="p.pdf").document_id
    w.run()
    w.ingestion.control.refine(context(USER), document_id, stages=["b"])
    w.run()
    return document_id, w.ingestion.search.capture_snapshot(context())


def _pages(hit):
    return sorted({location.page_number for location in hit.source_locations})


@pytest.mark.parametrize("query, page", [("sales", 1), ("billion", 2)])
def test_each_part_of_a_run_is_cited_with_its_own_words_and_place(world, query, page):
    _, snapshot = _joined(world, "the sales are", "one hundred billion")
    hits = world.ingestion.search.search(ranked(snapshot, query)).hits.items
    assert next((_pages(hit), hit.excerpt) for hit in hits) == (
        [page], "the sales are" if page == 1 else "one hundred billion")
    assert sorted((_pages(hit)[0], hit.excerpt) for hit in hits) == [(1, "the sales are"), (2, "one hundred billion")]


def test_an_exact_match_crosses_the_page_boundary_once(world):
    _, snapshot = _joined(world, "the code is ABC-", "123 as listed", joint="none")
    found = world.ingestion.search.search(exact(snapshot, ["ABC-123"], result_unit="occurrence"))
    [hit] = found.hits.items
    assert _pages(hit) == [1, 2] and hit.occurrence_count == 1
    span = hit.occurrences[0].char_span
    assert "the code is ABC-"[span.start:span.end] == "ABC-" and "ABC-123" in hit.excerpt
    # the second half is not an identifier of its own
    assert world.ingestion.search.search(exact(snapshot, ["123"])).hits.items == []
    # a page range that leaves out a part of the match does not hold it
    for pages in ([1, 1], [2, 2]):
        request = exact(snapshot, ["ABC-123"], filter={"page_range": {"start": pages[0], "end": pages[1]}})
        assert world.ingestion.search.search(request).hits.items == []



def test_the_code_scan_finds_a_value_split_by_a_page_break_and_cites_both_parts(world):
    from indexer.contract.search import ExactMatchCondition
    from indexer.tools.read import _run_matches, _runs, _Target

    document_id, _ = _joined(world, "the code is ABC-", "123 as listed", joint="none")
    generation = world.stores.publication.generation_state(document_id).active_generation
    elements = world.stores.models.list_elements(document_id, generation).items
    targets = [_Target(element, None) for element in elements]
    runs = _runs(world.stores.models, targets)
    first, second = (element.element_id for element in elements)

    def scan(value, within):
        condition = ExactMatchCondition(target="identifier", values=[value], normalization=["unicode_nfc"],
                                        match="exact")
        return _run_matches(runs, within, condition)

    assert scan("ABC-123", targets) == {first: "the code is ABC-", second: "123 as listed"}
    assert scan("ABC-123", targets[:1]) == {}  # the range holds half of it
    assert scan("123", targets) == {}  # the second half is not a value of its own
