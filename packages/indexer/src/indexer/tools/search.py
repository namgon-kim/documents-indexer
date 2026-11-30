"""`search` (6.3) over the search service (5.3–5.5): ranked search and exact-match scans."""
from pydantic import ValidationError

from indexer.contract.enums import CheckType
from indexer.contract.search import SearchRequest, SearchResponse
from indexer.contract.tools import SearchInput, ToolOutcome
from indexer.contract.values import CheckedRange, Continuation
from indexer.search.service import SearchError, SearchService, assessment_item
from indexer.store.model.interface import ModelStore
from indexer.tools.common import Item, RunScope, ToolFailure, ToolRun, element_evidence, fail, performed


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


def run_search(service: SearchService, models: ModelStore, scope: RunScope, search: SearchInput) -> ToolRun:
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


def _result(models: ModelStore, scope: RunScope, search: SearchInput, response: SearchResponse) -> ToolRun:
    channels = response.channels_used
    failed = [channel for channel in channels if channel.outcome in ("error", "partial")]
    normal = [channel for channel in channels if channel.outcome in ("ok", "empty")]
    target = _ranges(range_ for channel in channels for range_ in channel.target_ranges)
    completed = _ranges(range_ for channel in normal for range_ in channel.completed_ranges)
    unprocessed = _ranges(range_ for channel in failed for range_ in channel.target_ranges)
    exact = response.mode == "exact_match"
    continuation = response.hits.continuation
    method = CheckType.EXACT_MATCH_SCAN if exact else CheckType.RANKED_SEARCH
    exhaustive = bool(exact and response.exact_coverage.exhausted and not continuation.has_more and not failed)
    scope_done = performed(method, conditions=conditions_of(search), target=target, completed=completed,
                           unprocessed=unprocessed,
                           continuation=continuation if exact else Continuation(has_more=False, next_cursor=None),
                           exhaustive=exhaustive)
    items = search_items(models, scope, search, response)
    output = response.to_contract()
    if failed and not normal:
        return ToolRun(ToolOutcome.ERROR, scope_done.model_copy(update={"completed_ranges": []}), None, [],
                       failed[0].error)
    if failed:
        return ToolRun(ToolOutcome.PARTIAL, scope_done, output, items, failed[0].error)
    if items or continuation.has_more:
        return ToolRun(ToolOutcome.OK, scope_done, output, items)
    return ToolRun(ToolOutcome.EMPTY, scope_done, output, [])


def search_items(models: ModelStore, scope: RunScope, search: SearchInput, response: SearchResponse) -> list[Item]:
    exact = response.mode == "exact_match"
    items = []
    for hit in response.hits.items:
        ref = hit.element_ref
        element = models.get_element(ref.document_id, ref.generation, ref.element_id)
        if element is None:
            continue
        content = {"excerpt": hit.excerpt}
        if hit.rank is not None:
            content["rank"] = hit.rank
        if exact:
            content["matched_conditions"] = [condition.model_dump(mode="json", include={"target", "values"})
                                             for condition in search.exact_conditions or ()]
            if hit.occurrence_count is not None:
                content["occurrence_count"] = hit.occurrence_count
        items.append(Item(evidence=element_evidence(element, scope.snapshot_id, hit.excerpt), content=content,
                          assess=[assessment_item(element)], generated=hit.generated,
                          confidence=hit.provenance.confidence))
    return items
