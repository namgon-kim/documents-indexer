"""`search` (6.3) over the search service (5.3–5.5): ranked search and exact-match scans.

What a hit provides (6.9) is the element's own content, as for the reranker's input
(`search.service.rerank_text`): the excerpt is never its search representation (which may carry enclosing section
titles or other elements' captions), and the saved output carries the same excerpt.

An exact match also concludes about every element it scanned without a match (an empty result is a verified empty
set, 6.1): its completed ranges are judged again at provision like provided items (`ToolRun.inputs`), so a document
that is no longer provided is not a completed range.

Channels (6.1): a `partial` channel keeps its results and completed ranges; the rest of its targets are
unprocessed. Only when no channel worked at all is the call an `error`.
"""
from collections.abc import Sequence

from pydantic import ValidationError

from indexer.contract.enums import CheckType
from indexer.contract.search import SearchRequest, SearchResponse
from indexer.contract.tools import SearchInput, ToolOutcome
from indexer.contract.values import CheckedRange, Continuation
from indexer.search.service import SearchError, SearchService, focused_excerpt, rerank_text
from indexer.store.model.interface import ModelStore
from indexer.tools.common import (
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    element_evidence,
    fail,
    performed,
)


def _ranges(items) -> list[CheckedRange]:
    seen, result = set(), []
    for item in items:
        key = item.model_dump_json()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def conditions_of(search: SearchInput) -> list[str]:
    conditions = []
    if search.query:
        conditions.append(f"query={search.query}")
    for condition in search.exact_conditions or ():
        conditions.append(f"{condition.target}:{condition.match}=" + "|".join(condition.values))
    if search.filter is not None:
        conditions.append("filter=" + search.filter.model_dump_json(exclude_unset=True))
    if search.representation_kinds:
        conditions.append("kinds=" + ",".join(kind.value for kind in search.representation_kinds))
    return conditions


def run_search(service: SearchService, models: ModelStore, scope: RunScope,
               search: SearchInput) -> ToolRun:
    try:
        request = SearchRequest.model_validate({**search.to_contract(), "snapshot_id": scope.snapshot_id,
                                                "request_context": scope.request_context.to_contract()})
    except ValidationError as error:
        raise fail("TOOL_INPUT_INVALID", "the search input does not satisfy SearchRequest (5.3)") from error
    try:
        response = service.search(request)
    except SearchError as error:
        code = error.code
        if code == "INVALID_REQUEST":
            raise fail("TOOL_INPUT_INVALID", error.error.message) from error
        if code == "RESOURCE_NOT_FOUND":  # the snapshot is not this run's: an executor invariant (plan A-01)
            raise fail("INTERNAL_ERROR", "the run snapshot is not available to the search") from error
        raise ToolFailure(error.error, unsupported=code == "CAPABILITY_UNAVAILABLE") from error
    return _result(models, scope, search, response)


def _result(models: ModelStore, scope: RunScope, search: SearchInput,
            response: SearchResponse) -> ToolRun:
    channels = response.channels_used
    failed = [channel for channel in channels if channel.outcome in ("error", "partial")]
    normal = [channel for channel in channels if channel.outcome in ("ok", "empty", "partial")]
    target = _ranges(range_ for channel in channels for range_ in channel.target_ranges)
    completed = _ranges(range_ for channel in normal for range_ in channel.completed_ranges)
    unprocessed = _ranges(range_ for channel in failed for range_ in channel.target_ranges
                          if channel.outcome == "error" or range_ not in channel.completed_ranges)
    exact = response.mode == "exact_match"
    continuation = response.hits.continuation
    method = CheckType.EXACT_MATCH_SCAN if exact else CheckType.RANKED_SEARCH
    exhaustive = bool(exact and response.exact_coverage.exhausted and not continuation.has_more and not failed)
    scope_done = performed(method, conditions=conditions_of(search), target=target, completed=completed,
                           unprocessed=unprocessed,
                           continuation=continuation if exact else Continuation(has_more=False, next_cursor=None),
                           exhaustive=exhaustive)
    items = search_items(models, scope, search, response)
    output = provided_output(response, items)
    error = next((channel.error for channel in failed if channel.error is not None), None)
    if failed and not normal:  # every channel failed: only `error` channels remain here
        return ToolRun(ToolOutcome.ERROR, scope_done.model_copy(update={"completed_ranges": []}), None, [], error)
    if failed:
        return ToolRun(ToolOutcome.PARTIAL, scope_done, output, items, error)
    if items or continuation.has_more:
        return ToolRun(ToolOutcome.OK, scope_done, output, items)
    return ToolRun(ToolOutcome.EMPTY, scope_done, output, [])


def provided_output(response: SearchResponse, items: list[Item]) -> dict:
    """The saved output: the hits that have an item, each with the item's excerpt of the element (never the
    representation text)."""
    excerpts = {(item.evidence.element_ref.document_id, item.evidence.element_ref.element_id):
                item.content["excerpt"] for item in items
                if "context_of" not in item.content}  # boundary context is not what a hit shows
    output = response.to_contract()
    hits = []
    for hit in output["hits"]["items"]:
        key = (hit["element_ref"]["document_id"], hit["element_ref"]["element_id"])
        if key in excerpts:
            hits.append({**hit, "excerpt": excerpts[key]})
    output["hits"]["items"] = hits
    return output


def search_items(models: ModelStore, scope: RunScope, search: SearchInput,
                 response: SearchResponse) -> list[Item]:
    exact = response.mode == "exact_match"
    items = []
    for hit in response.hits.items:
        scope.check_deadline()
        ref = hit.element_ref
        element = models.get_element(ref.document_id, ref.generation, ref.element_id)
        if element is None:
            continue
        values = [value for condition in search.exact_conditions or () for value in condition.values] if exact else []
        # lines of the element's own content, chosen where the search matched
        excerpt = focused_excerpt(rerank_text(element), representation=None if exact else hit.excerpt,
                                  values=values)
        content = {"excerpt": excerpt}
        if hit.rank is not None:
            content["rank"] = hit.rank
        if exact:
            content["matched_conditions"] = [condition.model_dump(mode="json", include={"target", "values"})
                                             for condition in search.exact_conditions or ()]
            if hit.occurrence_count is not None:
                content["occurrence_count"] = hit.occurrence_count
        # A hit of a generated representation (an overview, a section summary) only points at its element: a lead,
        # shown as context and never a candidate of its own.
        items.append(Item(evidence=element_evidence(element, scope.snapshot_id, excerpt), content=content,
                          documents=[element.document_id], generated=hit.generated, confidence=hit.provenance.confidence,
                          context_only=hit.generated))
    return items + boundary_items(models, scope, response, items)


def boundary_items(models: ModelStore, scope: RunScope, response: SearchResponse,
                   items: Sequence[Item]) -> list[Item]:
    """The boundary context of the hits (5.4) as items of their own: evidence the model judges like any other,
    marked as no match and of unconfirmed connection. A part a hit of the same element already shows is not repeated;
    a hit's excerpt is chosen where the search matched, so it need not hold the end that meets the boundary."""
    shown: dict[tuple, list[str]] = {}  # {element: what its hits show of it}
    for item in items:
        ref = item.evidence.element_ref if item.evidence is not None else None
        if ref is not None:
            shown.setdefault((ref.document_id, ref.element_id), []).append(item.content["excerpt"])
    given: set[tuple] = set()  # one neighbour may be the end for one hit and the start for another
    found = []
    for hit in response.hits.items:
        for context in hit.boundary_context or ():
            ref = context.element_ref
            key = (ref.document_id, ref.element_id)
            part = (*key, ref.range.char_span.start, ref.range.char_span.end)
            element = (None if part in given or any(context.excerpt in text for text in shown.get(key, ()))
                       else models.get_element(ref.document_id, ref.generation, ref.element_id))
            if element is None:
                continue
            given.add(part)
            evidence = element_evidence(element, scope.snapshot_id, context.excerpt, ref=ref)
            if evidence is None:
                continue
            content = {"excerpt": context.excerpt, "context_of": hit.element_ref.element_id, "side": context.side,
                       "relation": "검색 일치 아님, 연결 미확인"}
            found.append(Item(evidence=evidence, content=content, documents=[element.document_id],
                              confidence=context.provenance.confidence))
    return found
