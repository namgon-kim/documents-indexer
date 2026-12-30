"""Which body texts meet across a page or figure boundary (contract 5.4), from the document model alone.

The readings do not say whether a paragraph goes on across such a boundary, so it is never joined: what a consumer
does with it is its own matter (search gives the other side as unconfirmed context, `search.boundary`)."""
from collections.abc import Mapping, Sequence

from indexer.contract.enums import ElementType, ParagraphBounds, RouteId, TextRole
from indexer.contract.model import Element
from indexer.contract.regions import EvidenceCoverage, SourceUnit
from indexer.contract.source_units import EvidenceKind, SourceUnitKind
from indexer.contract.values import CoverageGapReason, ElementPurpose

_PASSED_ROLES = frozenset({TextRole.HEADER, TextRole.FOOTER, TextRole.PAGE_NUMBER, TextRole.CAPTION})
_UNREAD = frozenset({CoverageGapReason.FAILED, CoverageGapReason.DEFERRED, CoverageGapReason.UNPROCESSED,
                     CoverageGapReason.METHOD_INCOMPLETE})


def unread_pages(units: Sequence[SourceUnit], coverage: Mapping[str, Sequence[EvidenceCoverage]]) -> frozenset[int]:
    """The pages whose body text a generation did not read, or did not read whole."""
    return frozenset(unit.ordinal for unit in units if unit.unit_kind == SourceUnitKind.PAGE and any(
        item.evidence_kind == EvidenceKind.BODY_TEXT and _UNREAD & set(item.extracted.reasons)
        for item in coverage.get(unit.source_unit_id, ())))


def is_body(element: Element) -> bool:
    return (element.element_type == ElementType.TEXT and element.text_role == TextRole.BODY
            and element.paragraph_bounds == ParagraphBounds.UNSTATED and element.purpose == ElementPurpose.CONTENT)


def pages_of(element: Element) -> list[int]:
    return sorted({location.page_number for location in element.source_locations if location.page_number})


def _unplaced(element: Element) -> bool:
    """Text of the file itself whose place on its page is not known: it may stand at either end of the page."""
    return (element.element_type == ElementType.TEXT and element.paragraph_bounds is None
            and element.purpose == ElementPurpose.CONTENT
            and element.provenance.route == RouteId.NATIVE_EXTRACTION)


def neighbour(elements: Sequence[Element], element: Element, step: int,
              unread: frozenset[int] = frozenset()) -> Element | None:
    """The body text before (`step = -1`) or after (`1`) `element` across a page or figure boundary, or None.
    `unread`: the pages whose text was not read."""
    if not is_body(element) or not pages_of(element):
        return None
    siblings = sorted((item for item in elements if item.parent_element_id == element.parent_element_id),
                      key=lambda item: item.order)
    index = next((i for i, item in enumerate(siblings) if item.element_id == element.element_id), None)
    if index is None:
        return None
    figure = False
    index += step
    while 0 <= index < len(siblings):
        item = siblings[index]
        if item.purpose == ElementPurpose.CONTENT and item.element_type == ElementType.FIGURE:
            figure = True
        elif item.purpose != ElementPurpose.CONTENT or item.element_type != ElementType.TEXT \
                or item.text_role not in _PASSED_ROLES:
            break
        index += step
    if not 0 <= index < len(siblings) or not is_body(siblings[index]) or not pages_of(siblings[index]):
        return None
    found = siblings[index]
    earlier, later = (found, element) if step < 0 else (element, found)
    last, first = pages_of(earlier)[-1], pages_of(later)[0]
    if first < last or first == last and not figure:  # the same page with no figure between is not a boundary
        return None
    if any(_unplaced(item) and {last, first} & set(pages_of(item)) for item in elements):
        return None
    between = set(range(last + 1, first))
    if between and (not figure or between & unread or between - {page for item in elements for page in pages_of(item)}):
        return None
    return found
