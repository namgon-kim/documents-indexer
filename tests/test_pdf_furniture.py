"""The headers, footers and page numbers the layout model took for body text (contract 3.6)."""
import pytest
from indexer.ingestion.routes.pdf_furniture import mark_furniture
from indexer.ingestion.routes.pdf_text import Line

HEIGHT = 842


def _element(text, y):
    return {"category": "paragraph", "content": {"text": text}, "_lines": [Line(text, 0, 100, 10, y)]}


def _pages(*edges):
    """One page per (first line, last line), with the same kind of body between."""
    pages = {number: [_element(first, 30), _element(f"body of page {number} goes on here", 300),
                      _element(f"more words of page {number}", 320), _element(last, 800)]
             for number, (first, last) in enumerate(edges, 1)}
    mark_furniture(pages, {number: HEIGHT for number in pages})
    return [[element["category"] for element in pages[number]] for number in sorted(pages)]


@pytest.mark.parametrize("numbers", [("i", "ii", "iii"), ("1", "2", "3"), ("- 1 -", "- 2 -", "- 3 -")])
def test_a_running_page_number_is_named(numbers):
    found = _pages(*[("Report", number) for number in numbers])
    assert [page[-1] for page in found] == ["page_number"] * 3


def test_a_running_line_without_digits_is_a_header_or_a_footer():
    found = _pages(*[("Annual Report", "All rights reserved")] * 3)
    assert [(page[0], page[-1]) for page in found] == [("page_header", "page_footer")] * 3


@pytest.mark.parametrize("lines", [("Total 1,000 won", "Total 2,000 won", "Total 3,000 won"),
                                   ("Appendix 1", "Appendix 2", "Appendix 3"),
                                   ("Company | 1", "Company | 2", "Company | 3")])
def test_a_line_mixing_digits_and_words_stays_body_text(lines):
    found = _pages(*[(line, line) for line in lines])
    assert all(set(page) == {"paragraph"} for page in found)


def test_lines_that_are_only_similar_stay_body_text():
    found = _pages(("harbor light", "harbor light"), ("harbor gold", "harbor gold"))
    assert all(set(page) == {"paragraph"} for page in found)


@pytest.mark.parametrize("last", ["결제 조건: 선불", "All rights reserved", "12000"])
def test_a_repeated_line_where_body_text_also_goes_stays_body_text(last):
    """One page's body reaches lower than the line stands, so the line is not in a margin."""
    pages = {number: [_element(f"order {number} details", 100), _element(last, 130)] for number in (1, 2)}
    pages[3] = [_element("order 3 details", 100), _element("a long page goes on to here", 700)]
    mark_furniture(pages, {number: HEIGHT for number in pages})
    assert all(element["category"] == "paragraph" for elements in pages.values() for element in elements)


def test_a_repeated_line_at_different_heights_stays_body_text():
    pages = {number: [_element(f"order {number} details", 100), _element("결제 조건: 선불", y)]
             for number, y in ((1, 300), (2, 450), (3, 600))}
    mark_furniture(pages, {number: HEIGHT for number in pages})
    assert all(element["category"] == "paragraph" for elements in pages.values() for element in elements)


def test_the_margin_is_measured_from_the_page_s_own_edge():
    """A landscape page among portrait ones: the footer stands as far from the bottom of each."""
    heights = {1: HEIGHT, 2: 595, 3: HEIGHT}
    pages = {number: [_element(f"body of page {number}", 100), _element(f"- {number} -", height - 30)]
             for number, height in heights.items()}
    mark_furniture(pages, heights)
    assert [pages[number][-1]["category"] for number in pages] == ["page_number"] * 3


def test_one_page_is_left_as_it_is():
    assert set(_pages(("Report", "1"))[0]) == {"paragraph"}


@pytest.mark.parametrize("empty", [(2,), (1,), (2, 3), (1, 3)])
def test_pages_with_no_text_are_passed_over(empty):
    pages = {number: [] if number in empty else [_element(f"Cover text {number}", 300)] for number in (1, 2, 3)}
    mark_furniture(pages, {number: HEIGHT for number in pages})
    assert all(element["category"] == "paragraph" for elements in pages.values() for element in elements)


def test_pages_of_running_lines_only_stay_body_text():
    pages = {number: [_element("Report", 30)] for number in (1, 2, 3)}
    mark_furniture(pages, {number: HEIGHT for number in pages})
    assert [pages[n][0]["category"] for n in (1, 2, 3)] == ["paragraph"] * 3  # no body text shows the margin
