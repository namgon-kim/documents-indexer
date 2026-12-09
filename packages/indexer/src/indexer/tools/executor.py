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
8. the implementation runs within the call's `deadline_ms` (6.1, the time the run controller reserved): the
   remaining time is carried to the bounded operations (`indexer.deadline`: PostgreSQL `statement_timeout`, Qdrant
   and model request timeouts) and the deadline is checked at the tool boundary — before the implementation starts, after it returns, before the
   step-10 rerun and after the provision check — and a call past it is `error` with `DEADLINE_EXCEEDED`
   (`timeout`, 1.8) whose late results are neither saved as performed nor provided;
9. every returned item passes `can_access` again (current values) and the pre-provision check
   (`security.ensure_assessed`, trigger `query`); request-only restrictions (`incomplete`) stay as unprocessed
   ranges of a `partial` result and are not returned;
10. when an item fell out because of access or assessment, the call runs once more over what is valid now (the
    search prefilter and the direct checks leave the document out); if items still fall out, `partial`;
11. the outcome follows 6.1 (failures are never `empty`) and the result is saved immutably
    (`RunStore.save_tool_result`); the ModelView is built afterwards from the ledger's item refs (`model_view`).

A saved result reused later (8.6 resume, 8.3 shared results, a call's evidence rebuilt) goes through `rehydrate`:
the stored result stays as saved, and what is returned is the result usable now — step 9 again with current values,
and when items fall out, the same settlement as step 10 without a rerun (`partial`, the content and the ranges of
documents no longer accessible left out without a trace, request-only restrictions as unprocessed ranges).
"""
import contextvars
import logging
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Literal, NamedTuple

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
    PerformedScope,
    ReadInput,
    ReadView,
    ScanMatch,
    SearchInput,
    ToolCall,
    ToolName,
    ToolOutcome,
    ToolResult,
)
from indexer.contract.values import CheckedRange, ElementRef, SourceRange
from indexer.datasets.access import DatasetAccess
from indexer.datasets.errors import DatasetQueryError
from indexer.deadline import DeadlineExceeded, call_deadline
from indexer.security import NOT_COMPLETED, check_incomplete_error
from indexer.security.elements import element_check_items
from indexer.store.documents.interface import DocumentStore
from indexer.store.errors import StoreError
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore
from indexer.tools import query as query_tool
from indexer.tools import read as read_tool
from indexer.tools.calculate import run_calculate
from indexer.tools.common import (
    Facts,
    Input,
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    accessible,
    fail,
    nothing_performed,
)
from indexer.tools.relations import relation_items, run_get_relations, run_lookup_entity
from indexer.tools.search import exact_inputs, run_search, search_items

LOG = logging.getLogger(__name__)
MAX_CARDS = 4  # tables one assist request describes for SQL (`table_cards`)
ASSESS_PARALLEL = 4  # documents whose pre-provision checks run at the same time (`_assessed`)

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
        return query_tool.parse_query(data)
    try:
        return _INPUTS[tool].model_validate(data)
    except ValidationError as error:
        raise fail("TOOL_INPUT_INVALID", f"the {tool.value} input does not satisfy its contract: "
                   + query_tool.validation_reasons(error)) from error


def default_method(tool: ToolName, data: Any) -> CheckType:
    if tool == ToolName.SEARCH and isinstance(data, SearchInput) and data.mode == "exact_match":
        return CheckType.EXACT_MATCH_SCAN
    if tool == ToolName.READ and isinstance(data, ReadInput) and data.mode == "scan":
        return CheckType.RANGE_SCAN
    if tool == ToolName.READ and isinstance(data, ReadInput) and data.mode == "overview":
        return CheckType.OVERVIEW_READ
    if tool == ToolName.LOOKUP_ENTITY and isinstance(data, LookupEntityInput) and data.mode == "occurrences":
        return CheckType.ENTITY_OCCURRENCE_SCAN
    return METHOD[ToolName(tool)]


class Provision(NamedTuple):
    """Step 9's result (`ToolExecutor._provide`)."""
    items: list[Item]
    dropped: bool  # something fell out: access, the document no longer provided, a policy refusal of its content
    rerun: bool  # step 10 runs the call again (access or the document changed; never for a policy refusal)
    unchecked: list[CheckedRange]
    pending: Literal["retryable", "final"] | None  # a check did not complete (`_settled`)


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
    datasets: DatasetAccess
    search: Any  # search.service.SearchService
    security: Any  # security.SecurityService (None only where no content check applies)
    runs: Any  # store.runs.RunStore
    monotonic: Callable[[], float] = time.monotonic

    def execute(self, call: ToolCall, scope: RunScope, fencing_token: int, *,
                reserve: Callable[[], bool] | None = None) -> Executed:
        started = self.monotonic()
        deadline = started + call.deadline_ms / 1000
        try:
            data = parse_input(call.tool, call.input)
        except ToolFailure as failure:
            return self._save(call, self._failed(call.tool, None, failure), [], started, fencing_token)
        scope = replace(scope, check_deadline=lambda: self._bound(deadline))
        # Steps 2-10 run under the call's deadline (`indexer.deadline`): PostgreSQL statements, Qdrant requests and
        # model requests they reach take at most the time left. Saving the result (step 11) is not bounded.
        with call_deadline(max(0.0, deadline - self.monotonic())):
            run, items = self._attempt(call, scope, data, reserve, deadline)
            try:
                if run.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL) and not self._late(
                        deadline):
                    provided = self._provide(scope, run.items, run.inputs)
                    if provided.rerun and not self._late(deadline):  # step 10: once more over what is valid now
                        run, items = self._attempt(call, scope, data, None, deadline)
                        if run.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL):
                            provided = self._provide(scope, run.items, run.inputs)
                    if run.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL):
                        items = provided.items
                        run = self._settled(call.tool, run, provided)
            except ToolFailure as failure:  # the deadline passed during the provision check
                run, items = self._failed(call.tool, data, failure), []
            except (StoreError, DeadlineExceeded) as error:
                run, items = self._failed(call.tool, data, ToolFailure(error.error)), []
        if run.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL) and self._late(deadline):
            run, items = self._failed(call.tool, data, ToolFailure(_deadline_error())), []
        return self._save(call, run, items, started, fencing_token)

    def _late(self, deadline: float) -> bool:
        return self.monotonic() >= deadline

    def _bound(self, deadline: float) -> None:
        """`RunScope.check_deadline` of a call: the tools stop their bounded loops once the deadline passed."""
        if self._late(deadline):
            raise ToolFailure(_deadline_error())

    def rehydrate(self, tool: ToolName | str, data: dict[str, Any], stored: dict[str, Any], scope: RunScope
                  ) -> Executed:
        """A result saved earlier (8.6 resume, 8.3 shared results), as usable now: its items and its checked input
        are rebuilt from the stored output and stored elements (no tool runs again) with the first run's rules and
        checked for provision again with current values; the returned result follows them (step 10 settlement
        without a rerun). What can no longer be rebuilt (an element or dataset that is gone) is not provided and
        its range is unprocessed — a result that was empty is told apart from one whose items were lost. The stored
        result itself is never changed."""
        result = ToolResult.model_validate(stored)
        if result.outcome not in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL) or not result.output:
            return Executed(result, [])  # nothing was returned (an output emptied by provision included)
        name = ToolName(tool)
        parsed = parse_input(name, data)
        try:
            rebuilt = self._stored_items(name, parsed, result, scope)
            inputs, lost = self._stored_inputs(name, parsed, result, scope)
        except (ToolFailure, StoreError):  # the stored content cannot be read any more
            rebuilt, inputs = [], []
            lost = list(result.performed.target_ranges)
        lost += _unrebuilt(name, parsed, result.output, rebuilt)
        provided = self._provide(scope, rebuilt, inputs)
        provided = provided._replace(unchecked=provided.unchecked + [item for item in lost
                                                                     if item not in provided.unchecked])
        items = provided.items
        run = self._settled(name, ToolRun(result.outcome, result.performed, result.output, [], result.error),
                            provided)
        performed, output = run.performed, run.output
        if provided.dropped:  # no trace of documents no longer accessible (4.9)
            gone = self._inaccessible(scope, performed, output)
            performed, output = _without_documents(performed, gone), _output_without(output, gone)
        usable = result.model_copy(update={"outcome": run.outcome, "performed": performed, "output": output,
                                           "error": run.error})
        return Executed(ToolResult.model_validate(usable.to_contract()), items)

    def still_empty(self, calls: list[tuple[str, dict[str, Any], dict[str, Any]]], ranges: list[CheckedRange],
                    scope: RunScope) -> bool:
        """A verified empty result (`check_result`, 7.4) still holds with current values: the saved calls that
        performed its check (tool, input, saved result) are rebuilt and pass the pre-provision check again
        (`rehydrate`: the checked input of an exact scan is the content it concluded about), and together they
        still complete every checked range without returning anything. No search runs again."""
        completed: list[CheckedRange] = []
        for tool, data, stored in calls:
            executed = self.rehydrate(tool, data, stored, scope)
            if executed.result.outcome not in (ToolOutcome.OK, ToolOutcome.EMPTY, ToolOutcome.PARTIAL) \
                    or executed.items:
                return False
            completed += executed.result.performed.completed_ranges
        return bool(calls) and all(item in completed for item in ranges)

    def _stored_inputs(self, tool: ToolName, data: Any, result: ToolResult, scope: RunScope
                       ) -> tuple[list[Input], list[CheckedRange]]:
        """The checked input of a saved result, rebuilt as the first run built it (`_dispatch`)."""
        if tool == ToolName.READ and data.mode == "scan":
            return read_tool.scan_inputs(self.models, self.datasets, self.publication, scope, data)
        if tool == ToolName.SEARCH and data.mode == "exact_match":
            return exact_inputs(self.models, self.publication, scope,
                                list(result.performed.completed_ranges)), []
        return [], []

    def _inaccessible(self, scope: RunScope, performed: PerformedScope, output: dict[str, Any] | None) -> set[str]:
        documents = {item.document_id for ranges in (performed.target_ranges, performed.completed_ranges,
                                                     performed.unprocessed_ranges) for item in ranges}
        for channel in (output or {}).get("channels_used", []):
            documents |= {item["document_id"] for key in ("target_ranges", "completed_ranges")
                          for item in channel.get(key, [])}
        facts = Facts(self.documents)
        return {document for document in documents if not accessible(scope.request_context, facts, [document])}

    def _stored_items(self, tool: ToolName, data: Any, result: ToolResult, scope: RunScope) -> list[Item]:
        output = result.output
        if tool == ToolName.SEARCH:
            return search_items(self.models, scope, data, SearchResponse.model_validate(output))
        if tool == ToolName.READ and data.mode == "view":
            view = ReadView.model_validate(output)
            ref = view.element
            element = self.models.get_element(ref.document_id, ref.generation, ref.element_id)
            return read_tool.view_items(self.datasets, scope, view, element) if element else []
        if tool == ToolName.READ and data.mode == "overview":
            return read_tool.overview_items(self.models, scope, output)
        if tool == ToolName.READ and data.mode == "elements":
            refs = [ElementRef.model_validate(item) for item in output.get("elements", [])]
            return read_tool.element_items(self.models, self.datasets, scope, refs)
        if tool == ToolName.READ:
            matches = [ScanMatch.model_validate(item) for item in output.get("items", [])]
            return read_tool.scan_items(self.models, self.datasets, scope, data, matches)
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
            return relation_items(self.models, scope, page)
        if tool == ToolName.CALCULATE:
            calculated = CalculateOutput.model_validate(output)
            return [Item(evidence=calculated.evidence, content={"result": calculated.result.to_contract(),
                                                                 "warnings": calculated.warnings})]
        return []

    # --- steps 2-8 ------------------------------------------------------------------------------------------

    def _attempt(self, call: ToolCall, scope: RunScope, data: Any, reserve: Callable[[], bool] | None,
                 deadline: float) -> tuple[ToolRun, list[Item]]:
        try:
            self._check_call(call, scope, data)
            if reserve is not None and not reserve():
                raise ToolFailure(make_error("EXECUTION_LIMIT_EXHAUSTED", "the run's execution limits are used up"))
            if self._late(deadline):
                raise ToolFailure(_deadline_error())
            run = self._dispatch(call, scope, data)
        except ToolFailure as failure:
            return self._failed(call.tool, data, failure), []
        except (StoreError, DeadlineExceeded) as error:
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
            run = run_search(self.search, self.models, scope, data)
            if data.mode == "exact_match" and run.outcome != ToolOutcome.ERROR:
                run.inputs = exact_inputs(self.models, self.publication, scope,
                                          list(run.performed.completed_ranges))
            return run
        if tool == ToolName.READ:
            return read_tool.run_read(self.models, self.datasets, self.publication, scope, data)
        if tool == ToolName.QUERY:
            return query_tool.run_query(self.models, self.datasets, self.publication, scope, call.tool_call_id,
                                        data)
        if tool == ToolName.LOOKUP_ENTITY:
            return run_lookup_entity(data)
        if tool == ToolName.GET_RELATIONS:
            return run_get_relations(self.models, self.publication, Facts(self.documents), scope,
                                     data)
        return run_calculate(scope, call.tool_call_id, data)

    # --- steps 9-11 -----------------------------------------------------------------------------------------

    def _provide(self, scope: RunScope, items: list[Item], inputs: list[Input] = ()) -> Provision:
        """Step 9: access again with current values, then the pre-provision check per document — of the provided
        items and of the checked input a result concludes about (`Input`). Returns `Provision`: the items that
        pass; whether anything fell out (access, the document no longer provided, a policy refusal of its content)
        and whether step 10 runs the call again for it (access and the document only: the same call would meet a
        policy refusal again, #61 review R06); the ranges that are not a completed check now; and whether a check
        did not complete (`pending`: `retryable` when only transient call failures were left, `final` otherwise —
        a request-only restriction, another caller's assessment still running, the deadline)."""
        facts, context = Facts(self.documents), scope.request_context
        dropped, rerun, unchecked, candidates = False, False, [], []
        for item in items:
            if not accessible(context, facts, item.document_ids()):
                dropped = rerun = True
                continue
            candidates.append(item)
        checked_inputs = []
        for entry in inputs:
            if not accessible(context, facts, {assess.document_id for assess in entry.assess}):
                dropped = rerun = True
                unchecked += [item for item in entry.ranges if item not in unchecked]
                continue
            checked_inputs.append(entry)
        def generation(item: Item) -> int | None:
            return item.evidence.element_ref.generation if item.evidence and item.evidence.element_ref else None
        statuses, again = self._checks(scope, [(item.assess, generation(item)) for item in candidates]
                                       + [(entry.assess, entry.generation) for entry in checked_inputs])
        kept = []
        for index, item in enumerate(candidates):
            status = statuses.get(index, "provisionable")
            if status in ("withheld", "unavailable"):
                dropped = True
                rerun = rerun or status == "unavailable"
            elif status in NOT_COMPLETED:
                unchecked += [SourceRange(document_id=doc) for doc in item.document_ids()]
            else:
                kept.append(item)
        for offset, entry in enumerate(checked_inputs, len(candidates)):
            status = statuses.get(offset, "provisionable")
            if status != "provisionable":
                dropped = dropped or status in ("withheld", "unavailable")
                rerun = rerun or status == "unavailable"
                unchecked += [item for item in entry.ranges if item not in unchecked]
        left = [index for index, status in statuses.items() if status in NOT_COMPLETED]
        # retryable only when every check that did not complete may complete when tried again: the retryability
        # of the errors themselves (#61 review R06-2)
        pending = None if not left else "retryable" if all(again.get(index, False) for index in left) else "final"
        return Provision(kept, dropped, rerun, unchecked, pending)

    def table_cards(self, scope: RunScope, refs: list[ElementRef], question: str) -> list[dict]:
        """Cards of the dataset tables among `refs` for writing SQL (design table-datasets §7.4): columns with
        types, units and roles, a few frequent values, and the stored values that contain a term of the question
        (value linking, run in a query process). A card is made only for a table whose check items pass the
        pre-provision check (`security.elements`: they cover its rows and caption); the text of its context
        elements is checked by their own items (`_card_context`).

        A unit is confirmed only from a cell or a column's lowest header; the evidence the agent judges the other
        units from comes with the card before it writes SQL: the caption, a column's `header_path` (its upper
        headers), `context` (`_card_context`: caption and footnotes linked to the table, text near it) and
        `cell_notes`, the footnote marks its values carry (`*`, `주1)`), whose meaning the footnotes give."""
        cards, seen = [], set()
        for ref in refs:
            key = (ref.document_id, ref.generation, ref.element_id)
            if key in seen or len(cards) >= MAX_CARDS:
                continue
            seen.add(key)
            element = self.models.get_element(ref.document_id, ref.generation, ref.element_id)
            dataset = self.datasets.dataset(element) if self.datasets is not None else None
            if dataset is None or not accessible(scope.request_context, Facts(self.documents), {ref.document_id}):
                continue
            # everything a card shows (column names, examples, matched values, cell notes, the caption) comes from
            # the table's content, which its check items cover: a table that does not pass gives no card
            if not self._table_provisionable(scope, element):
                continue
            whole = ref.model_copy(update={"range": None})
            columns = [{"name": column.name, "type": column.value_type.value, "role": column.role,
                        **({"header_path": column.header_path} if len(column.header_path) > 1 else {}),
                        **({"unit": column.unit} if column.unit else {}),
                        **({"unit_state": column.unit_state} if column.unit_state != "not_applicable" else {}),
                        **({"column_kind": column.kind} if column.kind != "data" else {}),
                        **({"empty": column.null_count} if column.null_count else {}),
                        **({"unparsed": column.unparsed_count} if column.unparsed_count else {}),
                        "examples": column.top_values[:5]} for column in dataset.columns
                       if column.role != "unit_scale"]  # a cross table's scale is applied in its view, not a column
            matching = self._matching_values(whole, element, dataset, question)
            card = {"element_ref": whole.to_contract(), "alias": f"t{len(cards) + 1}", "caption": dataset.caption,
                    "shape": dataset.shape, "layout": dataset.layout, "structure": dataset.structure_state,
                    "rows": dataset.row_count, "columns": columns}
            if matching:
                card["matching_values"] = matching
            context = self._card_context(scope, element, dataset.caption)
            if context:
                card["context"] = context
            try:
                notes, notes_complete = self.datasets.notes(whole, element, dataset)
            except DatasetQueryError:
                notes, notes_complete = [], False
            if notes:
                card["cell_notes"] = notes
                if not notes_complete:
                    card["cell_notes_complete"] = False
            cards.append(card)
        return cards

    def _card_context(self, scope: RunScope, element, caption: str | None) -> dict[str, list[dict]]:
        """`query_tool.context_elements` of a table: `linked` (structurally linked) and `nearby` (reference
        context). Each passes the pre-provision check as a whole element; one that does not is left out."""
        found = query_tool.context_elements(self.models, element, caption)
        if not found:
            return {}
        withheld = self._assessed(scope, [(element_check_items(item), item.generation)
                                          for _, _, item in found])
        context: dict[str, list[dict]] = {}
        for position, (group, text, _) in enumerate(found):
            if position not in withheld:
                context.setdefault(group, []).append(text.to_contract())
        return context

    def _matching_values(self, ref: ElementRef, element, dataset, question: str) -> dict[str, list[str]]:
        terms = [term for term in re.findall(r"[\w]+", question) if len(term) >= 2][:12]
        if not terms:
            return {}
        try:
            cells = self.datasets.candidates(ref, element, dataset, terms, limit=500)
        except Exception:  # noqa: BLE001 - value linking is a help (too many candidates, a failed query)
            return {}
        by_col = {col: column.name for column in dataset.columns for col in column.src_cols}
        headers = {(cell["row"], cell["col"]) for cell in element.extension.data.get("cells") or ()
                   if cell.get("is_header")}
        found: dict[str, list[str]] = {}
        for (row, col), text in sorted(cells.items()):
            name = by_col.get(col)
            if name is None or (row, col) in headers or not text.strip():
                continue
            values = found.setdefault(name, [])
            if text not in values and len(values) < 5:
                values.append(text)
        return found

    def _table_provisionable(self, scope: RunScope, element) -> bool:
        return not self._assessed(scope, [(element_check_items(element), element.generation)])

    def _assessed(self, scope: RunScope, entries: list[tuple[list[Any], int | None]]) -> dict[int, str]:
        """The worst pre-provision status of each entry (`_checks`)."""
        return self._checks(scope, entries)[0]

    def _checks(self, scope: RunScope, entries: list[tuple[list[Any], int | None]]
                ) -> tuple[dict[int, str], dict[int, bool]]:
        """The worst pre-provision status of each entry (its check items, its generation), per document, and for
        an entry whose check did not complete whether trying again may complete it (every such item's
        `ProvisionCheck.retryable`)."""
        if self.security is None:
            return {}, {}
        by_document: dict[str, list[tuple[int, Any, int | None]]] = {}
        for index, (assess_items, generation) in enumerate(entries):
            for assess in assess_items:
                by_document.setdefault(assess.document_id, []).append((index, assess, generation))
        worst: dict[int, str] = {}
        again: dict[int, bool] = {}
        order = {"provisionable": 0, "failed": 1, "timeout": 2, "incomplete": 3, "unavailable": 4, "withheld": 5}
        scope.check_deadline()
        context = contextvars.copy_context()

        def assess(pair: tuple[str, list]) -> tuple[list, Any]:
            document_id, found = pair
            generation = next((entry[2] for entry in found if entry[2] is not None), None)
            return found, self.security.ensure_assessed(document_id, [entry[1] for entry in found], "query",
                                                        scope.request_context, generation=generation,
                                                        run_id=scope.run_id)

        # documents are checked independently (one model call each when not checked before): at the same time,
        # each in a copy of this call's context (its deadline)
        with ThreadPoolExecutor(max_workers=min(ASSESS_PARALLEL, len(by_document) or 1)) as pool:
            results = list(pool.map(lambda pair: context.copy().run(assess, pair), by_document.items()))
        for found, check in results:
            for position, ((index, _, _), status) in enumerate(zip(found, check.statuses, strict=True)):
                if order[status] > order[worst.get(index, "provisionable")]:
                    worst[index] = status
                if status in NOT_COMPLETED:
                    again[index] = again.get(index, True) and check.retryable_at(position)
        scope.check_deadline()
        return worst, again

    @staticmethod
    def _settled(tool: ToolName, run: ToolRun, provided: Provision) -> ToolRun:
        """Step 10's settlement: what did not pass is not returned, and the ranges that are not a completed check
        now leave `completed_ranges` for `unprocessed_ranges`; the call is `partial`. When a pre-provision check
        did not complete, the result says so (`SECURITY_CHECK_INCOMPLETE`): retryable only when what was left
        were transient call failures; a request-only restriction, another caller's running assessment or the
        deadline would meet the same call again in this run (#61 review R06)."""
        items, dropped, unchecked = provided.items, provided.dropped, provided.unchecked
        if not dropped and not unchecked:
            return run
        output = _filtered_output(tool, run.output or {}, items)
        done = run.performed
        unprocessed = list(done.unprocessed_ranges) + [item for item in unchecked if item not in done.unprocessed_ranges]
        performed = done.model_copy(update={
            "completed_ranges": [item for item in done.completed_ranges if item not in unchecked],
            "unprocessed_ranges": unprocessed, "exhaustive": done.exhaustive and not unchecked and not dropped})
        error = run.error
        if provided.pending is not None and error is None:
            error = check_incomplete_error(provided.pending == "retryable")
        # Content that lost access is left out without a trace of its document (4.9); the call is still not a
        # normal completion (plan A-01 step 10), so it is `partial`.
        return ToolRun(ToolOutcome.PARTIAL, performed, output, items, error, run.inputs)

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


def _unrebuilt(tool: ToolName, data: Any, output: dict[str, Any], items: list[Item]) -> list[CheckedRange]:
    """Elements a saved result returned that its rebuilt items no longer hold (the element or dataset is gone)."""
    if tool == ToolName.QUERY:
        return [] if items else [table.target.model_copy(update={"range": None}) for table in data.tables]
    if tool == ToolName.SEARCH:
        returned = [hit["element_ref"] for hit in output.get("hits", {}).get("items", [])]
    elif tool == ToolName.READ and data.mode == "view":
        returned = [ReadView.model_validate(output).element] + list(ReadView.model_validate(output).context_elements
                                                                   or ())
        returned = [{"document_id": item.document_id, "generation": item.generation, "element_id": item.element_id,
                     "element_type": item.element_type} for item in returned]
    elif tool == ToolName.READ:
        returned = [match["element_ref"] for match in output.get("items", [])]
    else:
        return []
    held = {(item.evidence.element_ref.document_id, item.evidence.element_ref.element_id)
            for item in items if item.evidence is not None and item.evidence.element_ref is not None}
    lost = []
    for ref in returned:
        if (ref["document_id"], ref["element_id"]) not in held:
            found = ElementRef.model_validate({**ref, "range": None})
            if found not in lost:
                lost.append(found)
    return lost


def _deadline_error():
    return make_error("DEADLINE_EXCEEDED", "the tool call passed its deadline")


def _without_documents(performed: PerformedScope, documents: set[str]) -> PerformedScope:
    def keep(ranges):
        return [item for item in ranges if item.document_id not in documents]
    return performed.model_copy(update={"target_ranges": keep(performed.target_ranges),
                                        "completed_ranges": keep(performed.completed_ranges),
                                        "unprocessed_ranges": keep(performed.unprocessed_ranges)})


def _output_without(output: dict[str, Any] | None, documents: set[str]) -> dict[str, Any] | None:
    """A search output without the channel ranges of `documents` (hits were already filtered)."""
    if not output or "channels_used" not in output or not documents:
        return output
    channels = [{**channel, **{key: [item for item in channel.get(key, []) if item["document_id"] not in documents]
                               for key in ("target_ranges", "completed_ranges")}}
                for channel in output["channels_used"]]
    return {**output, "channels_used": channels}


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
    if tool == ToolName.READ and "element" in output:
        # a view: nothing of it when its element did not pass; otherwise only the context elements that passed
        shown = output["element"]
        main = {(item.evidence.element_ref.document_id, item.evidence.element_ref.element_id) for item in items
                if not item.context_only and item.evidence is not None and item.evidence.element_ref is not None}
        if (shown["document_id"], shown["element_id"]) not in main:
            return {}
        context = [element for element in output.get("context_elements") or ()
                   if (element["document_id"], element["element_id"]) in refs]
        return {**output, "context_elements": context or None}
    if tool == ToolName.READ and "elements" in output and isinstance(output["elements"], list):
        # an elements read: only the elements (or spans) that passed, each by its own key
        passed = {item.key for item in items}
        return {**output, "elements": [ref for ref in output["elements"]
                                       if read_tool._ref_key(ElementRef.model_validate(ref)) in passed]}
    if tool == ToolName.READ and "documents" in output:
        # an overview read: only the entries that passed, each by its own key (a withheld summary leaves no text)
        passed = {item.key for item in items}
        documents = []
        for document in output["documents"]:
            entries = [entry for entry in document.get("entries", []) if read_tool.entry_key(entry) in passed]
            if entries:
                documents.append({**document, "entries": entries})
        return {**output, "documents": documents}
    if tool == ToolName.GET_RELATIONS and "items" in output:
        kept = {item.content.get("relation_id") for item in items}
        return {**output, "items": [relation for relation in output["items"] if relation["relation_id"] in kept],
                "total_count": None}
    return {} if not items else output
