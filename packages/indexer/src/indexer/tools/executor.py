"""The common tool executor (contract 6.1, 6.9; plan A-01). Rule-selected and model-proposed calls take the
same path.

Order (plan A-01 구현 결정: checks that need no target lookup first):
1. tool name (the six of 6.0) and the tool's input contract → `TOOL_INPUT_INVALID`;
2. `snapshot_id` and `request_context` equal the run's (the runtime builds the call, so a mismatch is an
   internal invariant violation → `INTERNAL_ERROR`);
3. the snapshot is retained → `SNAPSHOT_EXPIRED`;
4. element references and documents the input names directly pass `can_access` now → `EVIDENCE_NOT_FOUND` /
   `DOCUMENT_NOT_FOUND` (4.9 직접 조회: the same error for missing and inaccessible);
5. data policy: no tool sends content to a model except the search service's reranker, which decides its model
   under the combined policy itself (5.5); a policy refusal there is the search's own channel result;
6. target capability (3.10) → `unsupported` with `CAPABILITY_UNAVAILABLE` (raised by the implementations);
7. the runtime's reservation (8.2) → `EXECUTION_LIMIT_EXHAUSTED`;
8. the implementation runs;
9. every returned item passes `can_access` again (current values) and the pre-provision check
   (`security.ensure_assessed`, trigger `query`); request-only restrictions (`incomplete`) stay as unprocessed
   ranges of a `partial` result and are not returned;
10. when an item fell out because of access or assessment, the call runs once more over what is valid now (the
    search prefilter and the direct checks leave the document out); if items still fall out, `partial`;
11. the outcome follows 6.1 (failures are never `empty`) and the result is saved immutably
    (`RunStore.save_tool_result`); the ModelView is built afterwards from the ledger's item refs (`model_view`).
"""
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from indexer.contract.common import access_fingerprint
from indexer.contract.enums import CheckType
from indexer.contract.errors import make_error
from indexer.contract.model import read_relation
from indexer.contract.search import SearchResponse
from indexer.contract.tools import (
    CalculateInput,
    CalculateOutput,
    GetRelationsInput,
    LookupEntityInput,
    ReadInput,
    ReadView,
    ScanMatch,
    SearchInput,
    ToolCall,
    ToolName,
    ToolOutcome,
    ToolResult,
)
from indexer.contract.values import ElementRef, SourceRange
from indexer.store.documents.interface import DocumentStore
from indexer.store.errors import StoreError
from indexer.store.model.interface import DatasetStore, ModelStore
from indexer.store.publication.interface import PublicationStore
from indexer.tools import query as query_tool
from indexer.tools import read as read_tool
from indexer.tools.calculate import run_calculate
from indexer.tools.common import (
    Facts,
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    accessible,
    fail,
    nothing_performed,
)
from indexer.tools.relations import relation_items, run_get_relations, run_lookup_entity
from indexer.tools.search import run_search, search_items

LOG = logging.getLogger(__name__)

METHOD = {ToolName.SEARCH: CheckType.RANKED_SEARCH, ToolName.READ: CheckType.CONTENT_READ,
          ToolName.QUERY: CheckType.STRUCTURED_QUERY, ToolName.LOOKUP_ENTITY: CheckType.TARGET_IDENTIFICATION,
          ToolName.GET_RELATIONS: CheckType.RELATION_LOOKUP, ToolName.CALCULATE: CheckType.CALCULATION}
_INPUTS = {ToolName.SEARCH: SearchInput, ToolName.READ: ReadInput, ToolName.LOOKUP_ENTITY: LookupEntityInput,
           ToolName.GET_RELATIONS: GetRelationsInput, ToolName.CALCULATE: CalculateInput}


def parse_input(tool: ToolName | str, data: dict[str, Any]) -> Any:
    """Step 1: the tool is one of the six and the input satisfies its contract."""
    try:
        tool = ToolName(tool)
    except ValueError as error:
        raise fail("TOOL_INPUT_INVALID", "unknown tool (only the six tools of contract 6 exist)") from error
    if tool == ToolName.QUERY:
        return query_tool.parse_plan(data)
    try:
        return _INPUTS[tool].model_validate(data)
    except ValidationError as error:
        raise fail("TOOL_INPUT_INVALID", f"the {tool.value} input does not satisfy its contract") from error


def default_method(tool: ToolName, data: Any) -> CheckType:
    if tool == ToolName.SEARCH and isinstance(data, SearchInput) and data.mode == "exact_match":
        return CheckType.EXACT_MATCH_SCAN
    if tool == ToolName.READ and isinstance(data, ReadInput) and data.mode == "scan":
        return CheckType.RANGE_SCAN
    if tool == ToolName.LOOKUP_ENTITY and isinstance(data, LookupEntityInput) and data.mode == "occurrences":
        return CheckType.ENTITY_OCCURRENCE_SCAN
    return METHOD[ToolName(tool)]


@dataclass
class Executed:
    """A saved tool result and the items that passed provision (each with its evidence for the ledger)."""
    result: ToolResult
    items: list[Item] = field(default_factory=list)


@dataclass
class ToolExecutor:
    documents: DocumentStore
    publication: PublicationStore
    models: ModelStore
    datasets: DatasetStore
    search: Any  # search.service.SearchService
    security: Any  # security.SecurityService (None only where no content check applies)
    runs: Any  # store.runs.RunStore
    monotonic: Callable[[], float] = time.monotonic

    def execute(self, call: ToolCall, scope: RunScope, fencing_token: int, *,
                reserve: Callable[[], bool] | None = None) -> Executed:
        started = self.monotonic()
        try:
            data = parse_input(call.tool, call.input)
        except ToolFailure as failure:
            return self._save(call, self._failed(call.tool, None, failure), [], started, fencing_token)
        run, items = self._attempt(call, scope, data, reserve)
        if run.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL):
            items, dropped, incomplete = self._provide(scope, run.items)
            if dropped:  # step 10: once more over what is valid now
                run, items = self._attempt(call, scope, data, None)
                if run.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL):
                    items, dropped, incomplete = self._provide(scope, run.items)
            if run.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL):
                run = self._settled(call.tool, run, items, dropped, incomplete)
        return self._save(call, run, items, started, fencing_token)

    def rehydrate(self, tool: ToolName | str, data: dict[str, Any], stored: dict[str, Any], scope: RunScope
                  ) -> Executed:
        """The items of a result saved before a crash, rebuilt from the stored output and stored elements (no
        tool runs again, 8.6) and checked for provision again with current values."""
        result = ToolResult.model_validate(stored)
        if result.outcome not in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL) or result.output is None:
            return Executed(result, [])
        parsed = parse_input(tool, data)
        items = self._stored_items(ToolName(tool), parsed, result, scope)
        items, _, _ = self._provide(scope, items)
        return Executed(result, items)

    def _stored_items(self, tool: ToolName, data: Any, result: ToolResult, scope: RunScope) -> list[Item]:
        output = result.output
        if tool == ToolName.SEARCH:
            return search_items(self.models, scope, data, SearchResponse.model_validate(output))
        if tool == ToolName.READ and data.mode == "view":
            view = ReadView.model_validate(output)
            ref = view.element
            element = self.models.get_element(ref.document_id, ref.generation, ref.element_id)
            return read_tool.view_items(self.datasets, scope, view, element) if element else []
        if tool == ToolName.READ:
            matches = [ScanMatch.model_validate(item) for item in output.get("items", [])]
            return read_tool.scan_items(self.models, scope, [(m.element_ref, m.matched_condition, m.excerpt)
                                                             for m in matches])
        if tool == ToolName.QUERY:
            item = query_tool.stored_item(self.models, self.datasets, scope, result.tool_call_id, data, output)
            return [item] if item else []
        if tool == ToolName.GET_RELATIONS:
            start = data.from_
            page = []
            for record in output.get("items", []):
                relation = read_relation(record)
                outgoing = relation.source.to_contract() == start.to_contract()
                page.append((relation, "outgoing" if outgoing else "incoming"))
            return relation_items(scope, page)
        if tool == ToolName.CALCULATE:
            calculated = CalculateOutput.model_validate(output)
            return [Item(evidence=calculated.evidence, content={"result": calculated.result.to_contract(),
                                                                 "warnings": calculated.warnings})]
        return []

    # --- steps 2-8 ------------------------------------------------------------------------------------------

    def _attempt(self, call: ToolCall, scope: RunScope, data: Any,
                 reserve: Callable[[], bool] | None) -> tuple[ToolRun, list[Item]]:
        try:
            self._check_call(call, scope, data)
            if reserve is not None and not reserve():
                raise ToolFailure(make_error("EXECUTION_LIMIT_EXHAUSTED", "the run's execution limits are used up"))
            run = self._dispatch(call, scope, data)
        except ToolFailure as failure:
            return self._failed(call.tool, data, failure), []
        except StoreError as error:
            return self._failed(call.tool, data, ToolFailure(error.error)), []
        except Exception:
            LOG.exception("tool %s failed", call.tool)
            return self._failed(call.tool, data, ToolFailure(make_error("INTERNAL_ERROR", "the tool failed"))), []
        return run, run.items

    def _check_call(self, call: ToolCall, scope: RunScope, data: Any) -> None:
        if call.snapshot_id != scope.snapshot_id or access_fingerprint(call.request_context) != access_fingerprint(
                scope.request_context) or call.run_id != scope.run_id:
            raise ToolFailure(make_error("INTERNAL_ERROR", "the call does not carry the run's snapshot and context"))
        try:
            snapshot = self.publication.get_snapshot(scope.snapshot_id)
        except StoreError as error:
            raise ToolFailure(error.error) from error
        if snapshot is None:
            raise ToolFailure(make_error("INTERNAL_ERROR", "the run's snapshot does not exist"))
        refs, documents = self._direct(call.tool, data)
        facts = Facts(self.documents)
        context = scope.request_context
        if refs and not accessible(context, facts, {ref.document_id for ref in refs}):
            raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
        if documents and not accessible(context, facts, documents):
            raise fail("DOCUMENT_NOT_FOUND", "문서를 찾을 수 없습니다.")

    @staticmethod
    def _direct(tool: ToolName, data: Any) -> tuple[list[ElementRef], set[str]]:
        if tool == ToolName.READ:
            refs, documents = read_tool.direct_refs(data)
            return refs, set(documents)
        if tool == ToolName.QUERY:
            return query_tool.direct_refs(data), set()
        if tool == ToolName.GET_RELATIONS:
            start = data.from_
            if start.element_ref is not None:
                return [start.element_ref], set()
            return [], {start.document_id} if start.document_id else set()
        if tool == ToolName.SEARCH and data.filter is not None:
            # Section filters name elements; other filter documents are narrowed silently by the search (4.9).
            return list(data.filter.section_refs or ()), set()
        return [], set()

    def _dispatch(self, call: ToolCall, scope: RunScope, data: Any) -> ToolRun:
        tool = ToolName(call.tool)
        if tool == ToolName.SEARCH:
            return run_search(self.search, self.models, scope, data)
        if tool == ToolName.READ:
            return read_tool.run_read(self.models, self.datasets, self.publication, scope, data)
        if tool == ToolName.QUERY:
            return query_tool.run_query(self.models, self.datasets, scope, call.tool_call_id, data)
        if tool == ToolName.LOOKUP_ENTITY:
            return run_lookup_entity(data)
        if tool == ToolName.GET_RELATIONS:
            return run_get_relations(self.models, self.publication, Facts(self.documents), scope, data)
        return run_calculate(scope, call.tool_call_id, data)

    # --- steps 9-11 -----------------------------------------------------------------------------------------

    def _provide(self, scope: RunScope, items: list[Item]) -> tuple[list[Item], bool, list[SourceRange]]:
        """Step 9: access again with current values, then the pre-provision check per document."""
        facts, context = Facts(self.documents), scope.request_context
        dropped, incomplete, candidates = False, [], []
        for item in items:
            documents = item.evidence.document_ids if item.evidence is not None else []
            if not accessible(context, facts, documents):
                dropped = True
                continue
            candidates.append(item)
        statuses = self._assessed(scope, candidates)
        kept = []
        for index, item in enumerate(candidates):
            status = statuses.get(index, "provisionable")
            if status == "withheld":
                dropped = True
            elif status == "incomplete":
                incomplete += [SourceRange(document_id=doc) for doc in item.evidence.document_ids]
            else:
                kept.append(item)
        return kept, dropped, incomplete

    def _assessed(self, scope: RunScope, items: list[Item]) -> dict[int, str]:
        if self.security is None:
            return {}
        by_document: dict[str, list[tuple[int, Any, int | None]]] = {}
        for index, item in enumerate(items):
            generation = item.evidence.element_ref.generation if item.evidence and item.evidence.element_ref else None
            for assess in item.assess:
                by_document.setdefault(assess.document_id, []).append((index, assess, generation))
        worst: dict[int, str] = {}
        order = {"provisionable": 0, "incomplete": 1, "withheld": 2}
        for document_id, entries in by_document.items():
            generation = next((entry[2] for entry in entries if entry[2] is not None), None)
            check = self.security.ensure_assessed(document_id, [entry[1] for entry in entries], "query",
                                                  scope.request_context, generation=generation, run_id=scope.run_id)
            for (index, _, _), status in zip(entries, check.statuses, strict=True):
                if order[status] > order[worst.get(index, "provisionable")]:
                    worst[index] = status
        return worst

    @staticmethod
    def _settled(tool: ToolName, run: ToolRun, items: list[Item], dropped: bool,
                 incomplete: list[SourceRange]) -> ToolRun:
        if not dropped and not incomplete:
            return run
        output = _filtered_output(tool, run.output or {}, items)
        unprocessed = list(run.performed.unprocessed_ranges) + incomplete
        performed = run.performed.model_copy(update={"unprocessed_ranges": unprocessed,
                                                     "exhaustive": run.performed.exhaustive and not incomplete
                                                     and not dropped})
        # Content that lost access is left out without a trace of its document (4.9); the call is still not a
        # normal completion (plan A-01 step 10), so it is `partial`.
        return ToolRun(ToolOutcome.PARTIAL, performed, output, items, run.error)

    @staticmethod
    def _failed(tool: ToolName | str, data: Any, failure: ToolFailure) -> ToolRun:
        try:
            method = default_method(ToolName(tool), data) if data is not None else METHOD[ToolName(tool)]
        except ValueError:
            method = CheckType.RANKED_SEARCH
        outcome = ToolOutcome.UNSUPPORTED if failure.unsupported else ToolOutcome.ERROR
        return ToolRun(outcome, nothing_performed(method), None, [], failure.error)

    def _save(self, call: ToolCall, run: ToolRun, items: list[Item], started: float,
              fencing_token: int) -> Executed:
        try:
            tool = ToolName(call.tool)
        except ValueError:
            tool = ToolName.SEARCH
        elapsed = max(0, int((self.monotonic() - started) * 1000))
        result = ToolResult(tool_call_id=call.tool_call_id, tool=tool, outcome=run.outcome,
                            **({"error": run.error} if run.error is not None else {}), performed=run.performed,
                            **({"output": run.output} if run.output is not None else {}), elapsed_ms=elapsed)
        self.runs.save_tool_result(call.run_id, result.to_contract(), fencing_token)
        return Executed(result, items if run.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL)
                        else [])


def _filtered_output(tool: ToolName, output: dict[str, Any], items: list[Item]) -> dict[str, Any]:
    """The stored output without the content that did not pass provision (it is never returned)."""
    refs = {(item.evidence.element_ref.document_id, item.evidence.element_ref.element_id)
            for item in items if item.evidence is not None and item.evidence.element_ref is not None}
    if tool == ToolName.SEARCH and "hits" in output:
        hits = dict(output["hits"])
        hits["items"] = [hit for hit in hits.get("items", [])
                         if (hit["element_ref"]["document_id"], hit["element_ref"]["element_id"]) in refs]
        if hits.get("total_count") is not None:
            hits["total_count"] = None
        return {**output, "hits": hits}
    if tool == ToolName.READ and "items" in output:
        return {**output, "items": [match for match in output["items"]
                                    if (match["element_ref"]["document_id"], match["element_ref"]["element_id"])
                                    in refs], "total_count": None}
    if tool == ToolName.GET_RELATIONS:
        return output
    return {} if not items else output
