"""`search` (6.3) over the search service (5.3–5.5): ranked search and exact-match scans.

Pre-provision check (4.9, 6.9): what a hit provides is exactly what is checked, as for the reranker's input
(`search.service.rerank_text`). The excerpt is the element's own checked content, never its search representation
(which may carry enclosing section titles or other elements' captions); the saved output carries the same excerpt.
A dataset table's excerpt is its column summary, derived from its header cells, so those are checked with it
(`query.element_check_items`).
An exact match on a dataset table also reports facts derived from the cells it matched (occurrence counts and
positions), so its header cells and the matched cells are checked too (`_dataset_item`; design table-datasets §11:
the cells provided, not every row of the table).

An exact match also concludes about every element it scanned without a match (an empty result is a verified empty
set, 6.1): the elements of each completed document are its checked input (`exact_inputs`, an `Input` per document;
the search scope may have read fewer, never more), checked like provided items, so content that cannot pass keeps
its document from being a completed range.

Channels (6.1): a `partial` channel keeps its results and completed ranges; the rest of its targets are
unprocessed. Only when no channel worked at all is the call an `error`.
"""
import re
import unicodedata
from collections.abc import Sequence

from pydantic import ValidationError

from indexer.contract.enums import CheckType
from indexer.contract.model import Element
from indexer.contract.search import SearchRequest, SearchResponse
from indexer.contract.tools import SearchInput, ToolOutcome
from indexer.contract.values import CheckedRange, Continuation
from indexer.datasets.access import DatasetAccess
from indexer.element_types.bundle import element_ref
from indexer.search.service import SearchError, SearchService, assessment_item, rerank_text
from indexer.security import AssessmentItem
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore
from indexer.tools.common import (
    EXCERPT_CHARS,
    Input,
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    element_evidence,
    fail,
    performed,
)
from indexer.tools.query import cells_item, element_check_items, header_cells, keeps_every_cell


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


def run_search(service: SearchService, models: ModelStore, datasets: DatasetAccess, scope: RunScope,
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
    return _result(models, datasets, scope, search, response)


def _result(models: ModelStore, datasets: DatasetAccess, scope: RunScope, search: SearchInput,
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
    items = search_items(models, datasets, scope, search, response)
    output = checked_output(response, items)
    error = next((channel.error for channel in failed if channel.error is not None), None)
    if failed and not normal:  # every channel failed: only `error` channels remain here
        return ToolRun(ToolOutcome.ERROR, scope_done.model_copy(update={"completed_ranges": []}), None, [], error)
    if failed:
        return ToolRun(ToolOutcome.PARTIAL, scope_done, output, items, error)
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


def _dataset_item(datasets: DatasetAccess, element: Element, values: list[str]) -> AssessmentItem | None:
    """The cells an exact match provides in a dataset table: its header cells and the cells holding a searched
    value (what the hit's occurrences point at; design table-datasets §11)."""
    dataset = datasets.dataset(element)
    if dataset is None or keeps_every_cell(element):  # a small table's own item holds every cell
        return None
    try:
        found = datasets.candidates(element_ref(element), element, dataset, values)
    except Exception:  # noqa: BLE001 - the search left this table unconfirmed; only the header is provided
        found = {}
    cells = header_cells(element) | found
    return cells_item(element, dataset.source_location, cells)


def search_items(models: ModelStore, datasets: DatasetAccess, scope: RunScope, search: SearchInput,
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
        # lines of the element's checked content (`assessment_item`), chosen where the search matched
        excerpt = focused_excerpt(rerank_text(element), representation=None if exact else hit.excerpt,
                                  values=values)
        content = {"excerpt": excerpt}
        assess = element_check_items(element, datasets)  # a dataset table: plus the header cells
        if hit.rank is not None:
            content["rank"] = hit.rank
        if exact:
            content["matched_conditions"] = [condition.model_dump(mode="json", include={"target", "values"})
                                             for condition in search.exact_conditions or ()]
            if hit.occurrence_count is not None:
                content["occurrence_count"] = hit.occurrence_count
            cells = _dataset_item(datasets, element, values)
            if cells is not None:  # the header and the matched cells it points at
                assess = [assessment_item(element), cells]
        items.append(Item(evidence=element_evidence(element, scope.snapshot_id, excerpt), content=content,
                          assess=assess, generated=hit.generated, confidence=hit.provenance.confidence))
    return items


def exact_inputs(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
                 completed: list[CheckedRange]) -> list[Input]:
    """The checked input of an exact match: every element of each completed document generation of the snapshot,
    with the same check items a hit of it carries (`assessment_item`, dataset cells)."""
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
                assess += element_check_items(element, datasets)
            if not page.continuation.has_more:
                break
            cursor = page.continuation.next_cursor
        inputs.append(Input([range_], assess, generation))
    return inputs


_SPACE = re.compile(r"\s+")


def _fold(text: str) -> str:
    return _SPACE.sub(" ", unicodedata.normalize("NFKC", text or "")).strip().casefold()


def focused_excerpt(text: str, *, representation: str | None = None, values: Sequence[str] = (),
                    limit: int = EXCERPT_CHARS) -> str:
    """The excerpt of a hit: the element's own checked text, cut to the part the search matched.

    A text within `limit` is given whole. Otherwise its lines are chosen where the match is: the lines whose every
    cell (` | ` parts of a table row) appears in the matched representation (a ranked hit's row group or chunk),
    or the lines holding a searched value (an exact match). A table keeps its first line (the header) ahead of
    them; parts left out are marked `…`. Without a located match the excerpt is the text's beginning, as before.
    The excerpt is never other text than the element's: what is checked is still all of it."""
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    matched = _fold(representation or "")
    wanted = [_fold(value) for value in values if _fold(value)]

    def located(line: str) -> bool:
        folded = _fold(line)
        if not folded:
            return False
        if wanted and any(value in folded for value in wanted):
            return True
        if matched:
            cells = [_fold(cell) for cell in line.split(" | ")]
            cells = [cell for cell in cells if cell]
            return bool(cells) and all(cell in matched for cell in cells)
        return False

    chosen = [index for index, line in enumerate(lines) if index and located(line)]
    if not chosen:
        return text[:limit]
    keep = [0, *chosen] if " | " in lines[0] else chosen
    parts, used, last = [], 0, None
    for index in keep:
        line = lines[index]
        piece = (line if last is None or index == last + 1 else "…\n" + line)
        if used + len(piece) + 1 > limit:
            break
        parts.append(piece)
        used += len(piece) + 1
        last = index
    return "\n".join(parts) or text[:limit]
