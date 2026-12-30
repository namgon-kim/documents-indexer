"""Boundary context of search hits (contract 5.4): the other side of an open boundary (`indexer.element_types.boundaries`), given
with the hit as it is — nothing is joined or decided — within the response's size."""
from collections.abc import Callable, Sequence

from indexer.contract.model import Element
from indexer.contract.search import BoundaryContext, SearchHit
from indexer.contract.values import CharSpan, ElementRange
from indexer.element_types.boundaries import is_body, neighbour
from indexer.element_types.bundle import element_ref

CONTEXT_CHARS = 1000  # of one neighbour
RESPONSE_CHARS = 10_000  # of all neighbours of one response, apart from the hits themselves


def _context(found: Element, step: int) -> BoundaryContext:
    length = len(found.text)
    start, end = (max(0, length - CONTEXT_CHARS), length) if step < 0 else (0, min(length, CONTEXT_CHARS))
    ref = element_ref(found).model_copy(update={"range": ElementRange(kind="char_span",
                                                                      char_span=CharSpan(start=start, end=end))})
    return BoundaryContext(side="before" if step < 0 else "after", element_ref=ref, excerpt=found.text[start:end],
                           truncated=end - start < length, source_locations=found.source_locations,
                           provenance=found.provenance, quality_status=found.quality_status)


def with_boundary_context(hits: Sequence[SearchHit], element_of: Callable[[str, int, str], Element | None],
                          elements_of: Callable[[str, int], Sequence[Element]],
                          admitted: Callable[[Element, dict[str, Element]], bool],
                          unread_of: Callable[[str, int], frozenset[int]] = lambda *_: frozenset()
                          ) -> list[SearchHit]:
    """`hits` in result order with their neighbours, while the response's size allows. `element_of` and
    `elements_of` read the generation the snapshot fixes (all of it only for a hit that can have a neighbour);
    `admitted`: the search's scope conditions;
    `unread_of`: the generation's pages whose text was not read."""
    loaded: dict[tuple[str, int], tuple[Sequence[Element], dict[str, Element], frozenset[int]]] = {}
    room, result = RESPONSE_CHARS, []
    for hit in hits:
        key = (hit.element_ref.document_id, hit.element_ref.generation)
        element = element_of(*key, hit.element_ref.element_id)
        given, omitted = [], False
        steps = (-1, 1) if element is not None and is_body(element) else ()
        if steps and key not in loaded:
            elements = elements_of(*key)
            loaded[key] = elements, {item.element_id: item for item in elements}, unread_of(*key)
        for step in steps:
            elements, by_id, unread = loaded[key]
            found = neighbour(elements, element, step, unread)
            if found is None or not found.text or not admitted(found, by_id):
                continue
            context = _context(found, step)
            if len(context.excerpt) > room:
                omitted = True
                continue
            room -= len(context.excerpt)
            given.append(context)
        update = {**({"boundary_context": given} if given else {}),
                  **({"boundary_context_omitted": True} if omitted else {})}
        result.append(hit.model_copy(update=update) if update else hit)
    return result
