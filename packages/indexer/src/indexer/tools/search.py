"""`search` (6.3) over the search service (5.3–5.5): ranked search and exact-match scans.

Pre-provision check (4.9, 6.9): what a hit provides is exactly what is checked, as for the reranker's input
(`search.service.rerank_text`). The excerpt is the element's own checked content, never its search representation
(which may carry enclosing section titles or other elements' captions); the saved output carries the same excerpt.
Every hit is checked by its element's check items (`security.elements.element_check_items`): a dataset table's
excerpt (its column summary) and the facts an exact match reports about its cells (occurrence counts and
positions) are derived from its content, which its items cover (all rows, assessed when the dataset was built).

An exact match also concludes about every element it scanned without a match (an empty result is a verified empty
set, 6.1): the elements of each completed document are its checked input (`exact_inputs`, an `Input` per document;
the search scope may have read fewer, never more), checked like provided items, so content that cannot pass keeps
its document from being a completed range.

Channels (6.1): a `partial` channel keeps its results and completed ranges; the rest of its targets are
unprocessed. Only when no channel worked at all is the call an `error`.
"""
from pydantic import ValidationError

from indexer.contract.enums import CheckType
from indexer.contract.search import SearchRequest, SearchResponse
from indexer.contract.tools import SearchInput, ToolOutcome
from indexer.contract.values import CheckedRange, Continuation
from indexer.search.service import SearchError, SearchService, focused_excerpt, rerank_text
from indexer.security import AssessmentItem
from indexer.security.elements import element_check_items
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore
from indexer.tools.common import (
    Input,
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
        response = service.search(request, run_id=scope.run_id)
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
    # documents whose candidates the search's pre-provision check could not complete (#61 review R06-1): not done
    unchecked = list(response.unchecked_ranges or ())
    left = {range_.document_id for range_ in unchecked}
    completed = _ranges(range_ for channel in normal for range_ in channel.completed_ranges
                        if range_.document_id not in left)
    unprocessed = _ranges([*(range_ for channel in failed for range_ in channel.target_ranges
                             if channel.outcome == "error" or range_ not in channel.completed_ranges),
                           *unchecked])
    exact = response.mode == "exact_match"
    continuation = response.hits.continuation
    method = CheckType.EXACT_MATCH_SCAN if exact else CheckType.RANKED_SEARCH
    exhaustive = bool(exact and response.exact_coverage.exhausted and not continuation.has_more and not failed
                      and not unchecked)
    scope_done = performed(method, conditions=conditions_of(search), target=target, completed=completed,
                           unprocessed=unprocessed,
                           continuation=continuation if exact else Continuation(has_more=False, next_cursor=None),
                           exhaustive=exhaustive)
    items = search_items(models, scope, search, response)
    output = checked_output(response, items)
    error = next((channel.error for channel in failed if channel.error is not None), None)
    if failed and not normal:  # every channel failed: only `error` channels remain here
        return ToolRun(ToolOutcome.ERROR, scope_done.model_copy(update={"completed_ranges": []}), None, [], error)
    if failed or unchecked:  # a check that did not complete is never an empty result
        return ToolRun(ToolOutcome.PARTIAL, scope_done, output, items, error or response.check_error)
    if items or continuation.has_more:
        return ToolRun(ToolOutcome.OK, scope_done, output, items)
    return ToolRun(ToolOutcome.EMPTY, scope_done, output, [])


def checked_output(response: SearchResponse, items: list[Item]) -> dict:
    """The saved output: the hits that have an item, each with the item's checked excerpt (never the
    representation text that was not checked)."""
    excerpts = {(item.evidence.element_ref.document_id, item.evidence.element_ref.element_id):
                item.content["excerpt"] for item in items}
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
        # lines of the element's checked content, chosen where the search matched
        excerpt = focused_excerpt(rerank_text(element), representation=None if exact else hit.excerpt,
                                  values=values)
        content = {"excerpt": excerpt}
        assess = element_check_items(element)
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
                          assess=assess, generated=hit.generated, confidence=hit.provenance.confidence,
                          context_only=hit.generated))
    return items


def exact_inputs(models: ModelStore, publication: PublicationStore, scope: RunScope,
                 completed: list[CheckedRange]) -> list[Input]:
    """The checked input of an exact match: every element of each completed document generation of the snapshot,
    with the check items a hit of it carries (`element_check_items`)."""
    inputs = []
    for range_ in completed:
        generation = publication.visible_generation(scope.snapshot_id, range_.document_id)
        if generation is None:
            continue
        assess: list[AssessmentItem] = []
        cursor = None
        while True:
            scope.check_deadline()
            page = models.list_elements(range_.document_id, generation, cursor=cursor, limit=1000)
            for element in page.items:
                if not element.source_locations:
                    continue
                assess += element_check_items(element)
            if not page.continuation.has_more:
                break
            cursor = page.continuation.next_cursor
        inputs.append(Input([range_], assess, generation))
    return inputs

