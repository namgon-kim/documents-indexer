"""The run service every entrypoint uses (API, `run-worker`): run creation, execution under the Run lease, cancel
requests, history views with re-exposure (9.5), progress events, conversations (7.8) and opening one citation
(9.3).

- Creating a run fixes its request context and read snapshot (4.4) and leaves it `queued`; `run-worker`s (or an
  inline runner of a development setup) lease and execute runs (8.6).
- History views never serialize stored records: a run shows `run_id`, `status`, `stop_reason`, `started_at`,
  `finished_at`; answers, turns and events pass `redaction.redact` with the requester's context (9.5).
- Opening a citation judges its evidence with the new request's context and the pre-provision check; missing,
  expired and inaccessible evidence give the same `EVIDENCE_NOT_FOUND` without details (9.3). Re-exposure applies
  the same check to every cited and depended-on evidence and to the inputs of derived results (9.5 rule 1-2).
"""
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from indexer.access import has_permission, permission_denied_error
from indexer.agent.redaction import external, redact
from indexer.agent.runtime import AgentDeps, LostRun, RunExecution
from indexer.contract.answer import Answer
from indexer.contract.base import CONTRACT_VERSION
from indexer.contract.common import (
    ConversationId,
    DocumentId,
    Permission,
    RequestContext,
    RunId,
)
from indexer.contract.enums import ElementType
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.model_refs import TaskType
from indexer.contract.runs import (
    TERMINAL_RUN_STATUSES,
    AnswerOptions,
    ExecutionLimits,
    ExecutionUsage,
    ModelOptions,
    RequestedScope,
    Run,
    RunRequest,
    RunStatus,
)
from indexer.contract.values import EvidenceRef
from indexer.search.service import SearchError, assessment_item
from indexer.store.errors import STORE_CODES, StoreError
from indexer.tools import query as query_tool
from indexer.tools.common import Facts, RunScope, accessible

LOG = logging.getLogger(__name__)
HISTORY_CHARS = 4000


class AgentError(Exception):
    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error

    @property
    def code(self) -> str:
        return self.error.code


def _error(code: str, message: str) -> AgentError:
    category = STORE_CODES.get(code)
    return AgentError(make_error(code, message, **({"category": category} if category else {})))


def _run_not_found() -> AgentError:
    return AgentError(make_error("RUN_NOT_FOUND", "실행을 찾을 수 없습니다.", category=ErrorCategory.NOT_FOUND))


def _evidence_not_found() -> AgentError:
    return AgentError(make_error("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다."))


def new_id() -> str:
    """UUIDv7 (1.1: time-ordered, never interpreted)."""
    millis = time.time_ns() // 1_000_000
    random = uuid.uuid4().int & ((1 << 74) - 1)
    value = (millis << 80) | (0x7 << 76) | ((random >> 62) << 64) | (0b10 << 62) | (random & ((1 << 62) - 1))
    return str(uuid.UUID(int=value))


def run_view(run: Run) -> dict[str, Any]:
    """The external representation of a `Run` (9.5)."""
    return {"run_id": run.run_id, "status": run.status.value,
            "stop_reason": run.stop_reason.value if run.stop_reason else None,
            "started_at": run.started_at.isoformat(), "finished_at": run.finished_at.isoformat()
            if run.finished_at else None}


@dataclass
class AgentService:
    deps: AgentDeps
    search: Any  # search.service.SearchService
    security: Any = None  # security.SecurityService
    ids: Callable[[], str] = new_id
    sleep: Callable[[float], None] = time.sleep

    @property
    def runs(self):
        return self.deps.runs

    # --- creation and execution -------------------------------------------------------------------------

    def create_run(self, context: RequestContext, question: str, *, conversation_id: str | None = None,
                   requested_scope: dict | None = None, answer_options: dict | None = None,
                   model_options: dict | None = None) -> Run:
        if not has_permission(context, Permission.DOCUMENT_SEARCH):
            raise AgentError(permission_denied_error())
        try:
            scope = RequestedScope.model_validate({"published_only": True, **(requested_scope or {})})
            options = AnswerOptions.model_validate({"allow_partial": False, "output_format": None,
                                                    **(answer_options or {})})
            models = ModelOptions.model_validate(model_options) if model_options else None
        except ValueError as error:
            raise _error("INVALID_REQUEST", "요청 입력값을 확인해 주세요.") from error
        if models is not None and models.model_selection:
            from indexer.model_gateway import ModelError, validate_selection

            try:
                validate_selection(models.model_selection, "question")
            except ModelError as error:
                raise AgentError(error.error) from error
        embedding = (models.model_selection or {}).get(TaskType.EMBEDDING) if models else None
        try:
            snapshot = self.search.capture_snapshot(context, embedding)
        except SearchError as error:
            raise AgentError(error.error) from error
        if conversation_id is not None:
            self.deps.conversations.create_conversation(ConversationId(conversation_id), context.actor)
        run_id = RunId(self.ids())
        now = self.deps.clock()
        try:
            request = RunRequest(run_id=run_id, conversation_id=conversation_id, question=question,
                                 requested_scope=scope, answer_options=options, request_context=context,
                                 model_options=models, created_at=now)
        except ValueError as error:
            raise _error("INVALID_REQUEST", "질문은 1–2000자입니다.") from error
        zero = ExecutionLimits(**dict.fromkeys(ExecutionLimits.model_fields, 0))
        run = Run(run_id=run_id, request=request, snapshot_id=snapshot.snapshot_id, status=RunStatus.QUEUED,
                  stop_reason=None, limits=self.deps.settings.limits, usage=ExecutionUsage(used=zero, reserved=zero),
                  model_usages=[], lease=None, cancel_requested=None, contract_version=CONTRACT_VERSION,
                  started_at=now, finished_at=None)
        return self.runs.create_run(run)

    def execute(self, run_id: RunId, owner: str) -> Run | None:
        """Lease the run and execute it here (development inline runner, `wait = true` without a worker)."""
        lease = self.runs.acquire_lease(run_id, owner, self.deps.settings.lease_ttl)
        run = self.runs.get_run(run_id)
        self._execute(run, lease.fencing_token)
        return self.runs.get_run(run_id)

    def work_once(self, owner: str) -> bool:
        """`run-worker`: lease the next open run without a live lease (a new one or one left by a crash)."""
        run = self.runs.claim_next(owner, self.deps.settings.lease_ttl)
        if run is None:
            return False
        self._execute(run, run.lease.fencing_token)
        return True

    def _execute(self, run: Run, token: int) -> None:
        started = time.monotonic()
        LOG.info("run %s started: status=%s token=%s", run.run_id, run.status.value, token)
        try:
            RunExecution(self.deps, run, token).execute()
        except LostRun:
            LOG.info("run %s lost its lease", run.run_id)
            return
        except Exception:
            LOG.exception("run %s stopped with an error", run.run_id)
        done = self.runs.get_run(run.run_id)
        if done is not None:  # the question and the answer are content: only the outcome is logged
            LOG.info("run %s ended: status=%s stop_reason=%s seconds=%.1f", run.run_id, done.status.value,
                     done.stop_reason.value if done.stop_reason else None, time.monotonic() - started)

    def wait(self, run_id: RunId, timeout_seconds: float, poll_seconds: float = 0.2) -> Run:
        deadline = time.monotonic() + timeout_seconds
        while True:
            run = self.runs.get_run(run_id)
            if run is None:
                raise _run_not_found()
            if run.status in TERMINAL_RUN_STATUSES or time.monotonic() >= deadline:
                return run
            self.sleep(poll_seconds)

    # --- cancel -----------------------------------------------------------------------------------------

    def cancel(self, context: RequestContext, run_id: RunId, owner: str) -> dict[str, Any]:
        try:
            self.runs.request_cancel(run_id, context.actor)
        except StoreError as error:
            raise AgentError(error.error) from error
        try:  # nobody holds the run (queued, or its runtime is gone): end it here by the cancel rule
            lease = self.runs.acquire_lease(run_id, owner, self.deps.settings.lease_ttl)
        except StoreError:
            lease = None
        if lease is not None:
            try:
                RunExecution(self.deps, self.runs.get_run(run_id), lease.fencing_token).finish_cancelled()
            except LostRun:
                pass
        return self.view(context, run_id)

    # --- history views (9.5) ----------------------------------------------------------------------------

    def _allowed(self, context: RequestContext):
        facts = Facts(self.deps.documents)
        return lambda documents: accessible(context, facts, documents)

    def _alive(self, context: RequestContext):
        """9.5 rule 1 for one evidence reference with the new request's context (4.9 common pre-provision check,
        reusing the recorded assessments):
        - a `query` result: the check items the first run checked — the target element and the cells the plan
          read — rebuilt from the run's immutable plan and saved output (`query_check_items`), never the target
          element's summary alone; a result whose table or dataset is gone fails;
        - an element: it still exists and passes (a range of it is checked as the whole element, a superset);
        - a `calculate` result: every input it was computed from passes (9.4: never independent of its inputs);
        - a verified empty result (`check_result`): the saved calls that performed its check are rebuilt and
          checked again for the new context — the content they concluded about included — and still complete every
          checked range (`ToolExecutor.still_empty`, the resume path); no search runs again."""
        def alive(ref: EvidenceRef) -> bool:
            if ref.kind == "query_result":
                return self._query_provisionable(context, ref)
            if ref.kind == "check_result":
                return self._empty_provisionable(context, ref)
            if ref.element_ref is not None and not self._element_provisionable(context, ref.element_ref):
                return False
            return all(alive(inner) for inner in ref.inputs or ())
        return alive

    def _empty_provisionable(self, context: RequestContext, ref: EvidenceRef) -> bool:
        ledger = self.runs.get_ledger(ref.run_id) or {}
        actions = {item.get("tool_call_id"): item for item in ledger.get("actions", []) if item.get("tool_call_id")}
        calls = []
        for call_id in ref.check_result.tool_call_ids:
            stored = self.runs.get_tool_result(ref.run_id, call_id) if call_id in actions else None
            if stored is None:
                return False
            calls.append((actions[call_id]["tool"], actions[call_id]["input"], stored))
        scope = RunScope(run_id=ref.run_id, snapshot_id=ref.snapshot_id, request_context=context, question="")
        try:
            return self.deps.executor.still_empty(calls, list(ref.check_result.checked_ranges), scope)
        except (StoreError, ValueError):
            return False

    def _query_provisionable(self, context: RequestContext, ref: EvidenceRef) -> bool:
        ledger = self.runs.get_ledger(ref.run_id) or {}
        action = next((item for item in ledger.get("actions", []) if item.get("tool_call_id") == ref.tool_call_id
                       and item.get("tool") == "query"), None)
        stored = self.runs.get_tool_result(ref.run_id, ref.tool_call_id) if action else None
        if stored is None or not stored.get("output"):
            return False
        query = query_tool.parse_query(action["input"])
        items = query_tool.query_check_items(self.deps.models, self.deps.datasets, query, stored["output"])
        if items is None:
            return False
        if self.security is None:
            return True
        by_document: dict[str, list] = {}
        for item in items:
            by_document.setdefault(item.source_range.document_id, []).append(item)
        generations = {table.target.document_id: table.target.generation for table in query.tables}
        return all(status == "provisionable" for document_id, found in by_document.items()
                   for status in self.security.ensure_assessed(document_id, found, "direct_read", context,
                                                               generation=generations.get(document_id)).statuses)

    def _element_provisionable(self, context: RequestContext, ref) -> bool:
        element = self.deps.models.get_element(ref.document_id, ref.generation, ref.element_id)
        if element is None:
            return False
        items = self._element_items(element, ref)
        if items is None:
            return False
        if self.security is None:
            return True
        check = self.security.ensure_assessed(element.document_id, items, "direct_read", context,
                                              generation=element.generation)
        return all(status == "provisionable" for status in check.statuses)

    def _element_items(self, element, ref) -> list | None:
        """The check items of an element citation, as its first provision checked them: an ordinary element by
        its content (`assessment_item`; a citation of part of it is checked as the whole element, a superset); a
        dataset table by its header cells and, for a cited range, the cells of that range (design table-datasets
        §12: a citation without a range is checked by the header and summary, never by reading every row). None:
        the dataset is gone."""
        extension = element.extension.data if element.extension and element.element_type == ElementType.TABLE \
            else {}
        if extension.get("representation") != "dataset":
            return [assessment_item(element)]
        dataset = self.deps.datasets.dataset(element)
        if dataset is None:
            return None
        cells = query_tool.header_cells(element)
        cited = getattr(ref, "range", None)
        if cited is not None and cited.kind in ("cell_range", "row_range"):
            span = cited.cell_range if cited.kind == "cell_range" else cited.row_range
            columns = (cited.cell_range.start_col, cited.cell_range.end_col) if cited.kind == "cell_range" else None
            cells |= self.deps.datasets.cells(ref.model_copy(update={"range": None}), element, dataset,
                                              rows=(span.start_row, span.end_row), columns=columns)
        return [assessment_item(element), query_tool.cells_item(element, dataset.source_location, cells)]

    def _evidence_lookup(self, run_id: RunId):
        ledger = self.runs.get_ledger(run_id) or {}
        refs = {item["evidence_id"]: item["evidence_ref"] for item in ledger.get("evidence", [])}
        return lambda evidence_id: EvidenceRef.model_validate(refs[evidence_id]) if evidence_id in refs else None

    def redacted_answer(self, context: RequestContext, run_id: RunId) -> Answer | None:
        stored = self.runs.get_answer(run_id)
        if stored is None:
            return None
        return redact(Answer.model_validate(stored), self._allowed(context), self._alive(context),
                      self._evidence_lookup(run_id))

    def view(self, context: RequestContext, run_id: RunId) -> dict[str, Any]:
        run = self.runs.get_run(run_id)
        if run is None:
            raise _run_not_found()
        answer = self.redacted_answer(context, run_id) if run.status in TERMINAL_RUN_STATUSES else None
        return {"run": run_view(run), "answer": external(answer) if answer else None}

    def events(self, context: RequestContext, run_id: RunId, after: int = 0) -> list[tuple[int, str, dict]]:
        """Stored events from `after`, each judged at delivery (10.3): `answer.delta` is not replayed,
        `answer.completed` carries the redacted answer (left out when nothing may be shown), coverage and
        actions that name inaccessible documents are left out."""
        if self.runs.get_run(run_id) is None:
            raise _run_not_found()
        allowed = self._allowed(context)
        delivered = []
        for event in self.runs.list_events(run_id, after):
            data = event.data
            if event.event == "answer.delta":
                continue
            if event.event == "answer.completed":
                answer = redact(Answer.model_validate(data), allowed, self._alive(context),
                                self._evidence_lookup(run_id))
                if answer is None:
                    continue
                data = external(answer)
            if event.event == "run.coverage":
                documents = _documents_in(data)
                if documents and not allowed(documents):
                    continue
            delivered.append((event.event_id, event.event, data))
        return delivered

    def conversation(self, context: RequestContext, conversation_id: ConversationId, cursor: str | None = None,
                     limit: int = 20) -> dict[str, Any]:
        state = self.deps.conversations.get_state(conversation_id)
        if state is None:
            raise AgentError(make_error("RESOURCE_NOT_FOUND", "대화를 찾을 수 없습니다."))
        start = int(cursor) if cursor and cursor.isdigit() else 0
        turns = state.turns[start:start + limit]
        allowed = self._allowed(context)
        items = []
        for turn in turns:
            answer = self.redacted_answer(context, turn["run_id"])
            items.append({"turn": self._turn_view(turn, answer, allowed), "answer": external(answer) if answer
                          else None})
        has_more = start + len(turns) < len(state.turns)
        return {"conversation_id": conversation_id, "turns": {
            "items": items, "continuation": {"has_more": has_more,
                                             "next_cursor": str(start + len(turns)) if has_more else None},
            "total_count": None}}

    def _turn_view(self, turn: dict, answer: Answer | None, allowed) -> dict[str, Any]:
        """7.8/9.5: the question and status, and only the accessible focus, clarifications and citations."""
        focus = turn.get("focus") or {}
        refs = [ref for ref in focus.get("element_refs", []) if allowed([ref["document_id"]])]
        conditions = [condition for condition in focus.get("conditions", [])
                      if condition.get("kind") != "document" or allowed(condition.get("value", "").split(","))]
        citations = {citation.citation_id for citation in answer.citations} if answer else set()
        clarifications = answer.clarifications if answer else []
        return {"run_id": turn["run_id"], "question": turn["question"], "answer_status": turn.get("answer_status"),
                "focus": {"entity_ids": [], "element_refs": refs, "conditions": conditions},
                "clarifications": [item.to_contract() for item in clarifications],
                "citations": [citation for citation in turn.get("citations", []) if citation in citations]}

    def history(self, run: Run) -> list[dict[str, Any]]:
        """Previous turns as goal-analysis input only (7.8): redacted with the new run's context, never search
        terms; earlier element references are past citations. `documents` (taken out before the model call)
        names the documents the shown answers rest on, for the external-transfer policy of the call."""
        conversation_id = run.request.conversation_id
        if not conversation_id:
            return []
        state = self.deps.conversations.get_state(conversation_id)
        if state is None:
            return []
        context = run.request.request_context
        allowed = self._allowed(context)
        found = []
        for turn in reversed([turn for turn in state.turns if turn["run_id"] != run.run_id]):
            if len(found) == self.deps.settings.history_turns:
                break
            answer = self.redacted_answer(context, turn["run_id"])
            view = self._turn_view(turn, answer, allowed)
            if answer is None and not view["clarifications"]:
                # A failed or cancelled turn has nothing to resolve a reference with; repeated, it made the goal
                # analysis copy the question into its plan instead of analysing it.
                continue
            documents = sorted({doc for claim in (answer.claims if answer else [])
                                for doc in claim.dependency_document_ids or ()}
                               | {doc for citation in (answer.citations if answer else [])
                                  for doc in citation.evidence_ref.document_ids})
            found.append({"question": turn["question"][:HISTORY_CHARS], "answer_status": view["answer_status"],
                          "answer": answer.body[:HISTORY_CHARS] if answer else None,
                          "clarifications": view["clarifications"],
                          "past_citations": [ref["element_id"] for ref in view["focus"]["element_refs"]],
                          "documents": documents})
        return found[::-1]

    # --- citations (9.3) --------------------------------------------------------------------------------

    def open_citation(self, context: RequestContext, run_id: RunId, number: int) -> dict[str, Any]:
        if not has_permission(context, Permission.DOCUMENT_SEARCH):
            raise AgentError(permission_denied_error())
        if self.runs.get_run(run_id) is None:
            raise _run_not_found()
        answer = self.redacted_answer(context, run_id)
        citation = next((item for item in (answer.citations if answer else []) if item.number == number), None)
        if citation is None:
            raise _evidence_not_found()
        if not self._alive(context)(citation.evidence_ref):
            raise _evidence_not_found()
        return {"citation": citation.to_contract(), "latest": None}


def _documents_in(value: Any) -> set[DocumentId]:
    found: set[DocumentId] = set()
    if isinstance(value, dict):
        if isinstance(value.get("document_id"), str):
            found.add(value["document_id"])
        for item in value.values():
            found |= _documents_in(item)
    elif isinstance(value, list):
        for item in value:
            found |= _documents_in(item)
    return found
