"""Execution control of one run (contract 8.1–8.6; structure 7.6, 7.9; plan A-07, A-09).

A fixed LangGraph control graph (structure 7.9 구현 형태) drives the nodes:

    analyze → judge ─(all required goals finished)→ answer → finalize
                ↑   └─ select ─┬─ execute ─┐
                │              └─ assist ──┤
                └──────────────────────────┘
    answer ─(a required claim removed, limits left)→ judge   (answering → running, 8.1)
    every node: a confirmed cancel request → cancel; an unrecoverable error → fail

The graph only orders the nodes; all state lives in the ledger saved to `RunStore` with compare-and-swap on
`state_version` and the lease token (8.6). LangGraph's own checkpointers are not used (plan F-09): a resumed run
rebuilds from the stored ledger. An action is saved as `running` before its tool call; after a crash the saved
tool result is applied without calling the tool again, and an action without a saved result becomes `failed`
(never completed without its result).

Stop reasons are recorded where execution actually stops (plan A-07 구현 결정): a cancel request at node entry →
`cancelled`; judge → `goals_resolved`; select → `no_executable_action` (or `cycle_detected` when every candidate
repeats an exhausted fingerprint); a refused reservation or the wall time → `limit_exhausted`; after a batch
without progress → `no_progress`. Goal verdicts and stop reasons are kept apart (8.5).
"""
import json
import logging
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from indexer.agent import answer as assembly
from indexer.agent import assist as assist_module
from indexer.agent import markdown
from indexer.agent.answer_status import decide
from indexer.agent.check_registry import PlannedGoal, checks_for, strictness
from indexer.agent.coverage import (
    TABLE_KINDS,
    TEXT_KINDS,
    SourceFacts,
    execution_of,
    scope_of,
    source_processing_of,
)
from indexer.agent.goal_analysis import SYSTEM as ANALYSIS_SYSTEM
from indexer.agent.goal_analysis import (
    AnalysisInvalid,
    analysis_payload,
    logical_depths,
    physical_pdf_pages,
    validate,
)
from indexer.agent.judgment import (
    ambiguity_holds,
    goal_outputs,
    goal_verdict,
    requirement_status,
    stances,
)
from indexer.agent.ledger import Ledger
from indexer.agent.limits import Budget
from indexer.agent.llm import AgentModelError, ModelCaller
from indexer.agent.redaction import redact
from indexer.agent.result_view import full_content
from indexer.agent.selector import (
    DISCOVERY,
    MODEL_RESOLVED,
    Selected,
    discovery,
    match_conditions,
    overview_targets,
    page_range_of,
    prerequisite_values,
    rule_input,
    select,
    source_read,
    substitute_scope,
)
from indexer.agent.settings import AgentSettings
from indexer.contract.agent import (
    TERMINAL_VERDICTS,
    Action,
    Check,
    CheckInput,
    CheckParameters,
    CheckState,
    Condition,
    GoalCandidate,
    GoalVerdict,
    RelevantSource,
    RequirementStatus,
    Stance,
)
from indexer.contract.answer import Answer, ClaimSupport
from indexer.contract.base import canonical_hash
from indexer.contract.common import CheckId, DocumentId, EvidenceId, GoalId, ToolCallId
from indexer.contract.enums import EXHAUSTIVE_CHECK_TYPES, CheckType
from indexer.contract.model_refs import TaskType
from indexer.contract.runs import TERMINAL_RUN_STATUSES, Run, RunStatus, StopReason
from indexer.contract.tools import ELEMENT_READ_MAX, OVERVIEW_DOCUMENTS, ToolCall, ToolName, ToolOutcome
from indexer.contract.values import CharSpan, ElementRange, ElementRef, Provenance, SourceRange
from indexer.deadline import run_deadline
from indexer.observability import log_event
from indexer.store.errors import StoreError
from indexer.tools import Executed, RunScope, ToolExecutor
from indexer.tools.common import Facts, accessible, make_evidence
from indexer.tools.query import unconfirmed_warnings

LOG = logging.getLogger(__name__)
SEARCHING = frozenset({CheckType.RANKED_SEARCH, CheckType.TARGET_IDENTIFICATION, CheckType.EXACT_MATCH_SCAN,
                       CheckType.RANGE_SCAN, CheckType.CONTENT_READ, CheckType.RELATION_LOOKUP})
STRUCTURED = frozenset({CheckType.STRUCTURED_QUERY, CheckType.CALCULATION})
DERIVED_KINDS = frozenset({"query_result", "calculation"})

UNSETTLED_CHECK = frozenset({CheckState.PENDING, CheckState.RUNNING, CheckState.AWAITING_CONTINUATION})
DONE = frozenset({CheckState.COMPLETED, CheckState.SUBSTITUTED})


class LostRun(Exception):
    """The lease or the open run is gone (another runtime, or the run ended): stop without writing."""


@dataclass
class AgentDeps:
    runs: Any  # store.runs.RunStore
    conversations: Any  # store.runs.ConversationStore
    documents: Any
    publication: Any
    models: Any
    datasets: Any
    executor: ToolExecutor
    caller: ModelCaller
    settings: AgentSettings
    clock: Callable[[], datetime]
    history: Callable[[Run], list[dict]] = lambda run: []  # previous turns for goal analysis (7.8)


class Flow(TypedDict):
    next: str


NODES = ("analyze", "judge", "select", "assist", "execute", "answer", "finalize", "cancel", "fail")


@dataclass
class Pending:
    """Work handed from one node to the next inside this runtime."""
    batch: list[Selected] = field(default_factory=list)
    assist_reason: str | None = None
    assist_requirements: list = field(default_factory=list)
    assist_checks: list[CheckId] = field(default_factory=list)
    assist_mark: str = ""
    assist_candidates: dict = field(default_factory=dict)


SETTLED_SEARCH = frozenset({CheckState.COMPLETED, CheckState.EXHAUSTED, CheckState.FAILED, CheckState.UNSUPPORTED})
MAX_INPUT_CORRECTIONS = 2  # assist rounds that may correct refused proposals (`_assist_need`)
_CORRECTABLE_QUERY_ERRORS = frozenset({"TOOL_INPUT_INVALID", "SQL_INVALID", "SQL_NOT_ALLOWED", "QUERY_LIMIT",
                                       "QUERY_TIMEOUT"})
# Warnings of a query the model can remove by rewriting its SQL, with what to change (design table-datasets §7.4).
_CORRECTABLE_WARNINGS = {
    "filter_value_not_found": "the result is empty because a text condition names no value of its column; rewrite "
                              "the condition with the column's stored values listed in unmatched_values",
    "truncated": "the result has more rows than are returned; aggregate or narrow it so every row is returned",
    "ambiguous_total_rows": "the rows read include rows that may be totals; read `<alias>__all` and keep "
                            "`_kind = 'data'` rows, or state in the interpretation why they belong",
}


def _correctable(check, result) -> str | None:
    """Why a structured query the model planned can be planned again, or None."""
    if check.check_type != CheckType.STRUCTURED_QUERY:
        return None
    if result.outcome == ToolOutcome.ERROR and result.error and result.error.code in _CORRECTABLE_QUERY_ERRORS:
        return f"{result.error.code}: {result.error.message}"
    warnings = (result.output or {}).get("warnings") or ()
    reasons = [reason for warning, reason in _CORRECTABLE_WARNINGS.items() if warning in warnings]
    return "; ".join(reasons) or None


class RunExecution:
    def __init__(self, deps: AgentDeps, run: Run, fencing_token: int):
        self.deps, self.run, self.token = deps, run, fencing_token
        self.request = run.request
        self.context = run.request.request_context
        stored = deps.runs.get_ledger(run.run_id)
        self.ledger = Ledger.load(stored) if stored else Ledger.empty(run.run_id, run.snapshot_id)
        self.saved = self.ledger.snapshot().to_contract() if stored else None
        self.budget = Budget.of(run.limits, run.usage)
        self.model_usages = list(run.model_usages)
        self.saved_usage = (run.usage, list(run.model_usages))
        self.status = run.status
        self.stop_reason: StopReason | None = None
        self.answer: Answer | None = None
        self._assist_rejected: list[dict[str, str]] = []  # proposals the last assist call refused (in memory)
        self._corrections = 0  # correction rounds used (`MAX_INPUT_CORRECTIONS`)
        self._reopened = False  # a check was reopened for correction since the last assist call (one round)
        self.pending = Pending()
        self.settled = False
        self.no_progress = 0
        self.answer_attempts = 0
        self.reopened: set[GoalId] = set()
        self.excluded: set[DocumentId] = set(self.ledger.excluded)  # 4.4: kept across a resume
        self.valid: set[EvidenceId] = set()
        self.withheld: set[EvidenceId] = set()  # no longer provided before answering (8.5)
        self.claim_judgments: dict = {}  # claim key → the model's entailment judgment in this run
        self.bytes_per_token: float | None = None  # measured on this run's calls (input estimate, 8.2)
        self.incomplete: set[GoalId] = set()  # goals whose result the answer model got only in part
        self.stale_calls: set[str] = set()  # calls whose input rests on an invalidated premise (7.6)
        self.coverage_sent: dict[str, str] = {}
        self.sources: SourceFacts | None = None
        self.call_evidence: dict[str, list[EvidenceId]] = {}
        self.result_content: dict[str, dict] = {}  # content_hash → the tool-result content of a derived result
        self.limit_hit = False

    # --- the graph --------------------------------------------------------------------------------------

    def execute(self) -> None:
        graph = StateGraph(Flow)
        for name in NODES:
            graph.add_node(name, self._node(name))
        graph.add_edge(START, "analyze")
        for name in NODES:
            graph.add_conditional_edges(name, lambda state: state["next"], {**{node: node for node in NODES},
                                                                             "end": END})
        try:
            graph.compile().invoke({"next": "analyze"}, {"recursion_limit": 100_000})
        except LostRun:
            log_event(LOG, "lease lost, stopping without writing", run_id=self.run.run_id)

    def _node(self, name: str):
        method = getattr(self, f"_{name}")

        def run_node(state: Flow) -> Flow:
            if name not in ("finalize", "cancel", "fail") and self._cancel_requested():
                return {"next": "cancel"}
            try:
                if name in ("finalize", "cancel", "fail"):  # recording how the run ended is never cut short
                    return {"next": method()}
                # Every other step shares the run's absolute deadline, the end of its wall time: the model work it
                # reaches outside a tool call (table cards, re-checks of saved results, the check right before the
                # answer) waits and calls only within it (#61 review R05). Tool calls get their own deadlines too.
                with run_deadline((self.run.limits.max_wall_time_ms - self._elapsed_ms()) / 1000):
                    return {"next": method()}
            except LostRun:
                raise
            except StoreError as error:
                if error.code in ("STALE_WORKER", "RUN_ALREADY_FINISHED", "RUN_LEASE_CONFLICT"):
                    raise LostRun() from error
                if name in ("fail", "cancel"):
                    raise
                log_event(LOG, "store error in a runtime step", logging.ERROR, exc_info=True, run_id=self.run.run_id,
                          step=name)
                return {"next": "fail"}
            except Exception:
                if name in ("fail", "cancel"):
                    raise
                log_event(LOG, "unrecoverable error in a runtime step", logging.ERROR, exc_info=True,
                          run_id=self.run.run_id, step=name)
                return {"next": "fail"}
        return run_node

    # --- persistence ------------------------------------------------------------------------------------

    def _cancel_requested(self) -> bool:
        current = self.deps.runs.get_run(self.run.run_id)
        if current is None or current.status in TERMINAL_RUN_STATUSES:
            raise LostRun()
        return current.cancel_requested is not None

    def _checkpoint(self, *, force: bool = False) -> None:
        candidate = self.ledger.snapshot(self.ledger.state_version + 1).to_contract()
        comparable = {**candidate, "state_version": None}
        if force or self.saved is None or comparable != {**self.saved, "state_version": None}:
            self.deps.runs.save_ledger(self.run.run_id, candidate, self.ledger.state_version, self.token)
            self.ledger.state_version += 1
            self.saved = candidate
            self.deps.runs.renew_lease(self.run.run_id, self.token, self.deps.settings.lease_ttl)
        usage = (self.budget.usage(), list(self.model_usages))
        if usage != self.saved_usage:
            self.deps.runs.record_usage(self.run.run_id, usage[0], usage[1], self.token)
            self.saved_usage = usage

    def _set_status(self, status: RunStatus) -> None:
        if self.status == status:
            return
        self.deps.runs.set_status(self.run.run_id, status, self.token)
        self.status = status
        self._event("run.status", {"status": status.value, "state_version": self.ledger.state_version},
                    f"status:{status.value}:{self.ledger.state_version}")

    def _event(self, event: str, data: dict, key: str) -> None:
        self.deps.runs.append_event(self.run.run_id, event, data, self.token, key)

    def _elapsed_ms(self) -> int:
        return int((self.deps.clock() - self.run.started_at).total_seconds() * 1000)

    def _exploration_ms(self) -> int:
        """The wall time exploration may use: the limit less the answer reserve (`answer_reserve_seconds`)."""
        limit = self.run.limits.max_wall_time_ms
        reserve = min(int(self.deps.settings.answer_reserve_seconds * 1000), limit // 3)
        return limit - reserve

    def _over_time(self) -> bool:
        """Exploration is over: the rest of the wall time is the answer's."""
        return self._elapsed_ms() > self._exploration_ms()

    def _source_facts(self) -> SourceFacts:
        if self.sources is None:
            snapshot = self.deps.publication.get_snapshot(self.run.snapshot_id)
            self.sources = SourceFacts(self.deps.publication, self.deps.models, snapshot)
        return self.sources

    # --- analyze ----------------------------------------------------------------------------------------

    def _analyze(self) -> str:
        self._set_status(RunStatus.RUNNING)
        if self.ledger.goals:
            self._recover_actions()
            return "judge"
        try:
            self.deps.publication.get_snapshot(self.run.snapshot_id)
        except StoreError:
            return "fail"  # RUN_NOT_RESUMABLE: the snapshot expired (8.6)
        history = self.deps.history(self.run)
        # Earlier answers carry document content: their documents' policies apply to this call (1.7).
        documents = sorted({doc for turn in history for doc in turn.pop("documents", [])})
        try:
            reply = self._model_call(True, TaskType.AGENT_REASONING, documents, ANALYSIS_SYSTEM,
                                     analysis_payload(self.request, history))
        except AgentModelError:
            return "fail"  # plan A-04: a final goal-analysis failure leaves no work (failed, internal_error)
        if reply is None:
            return "fail"
        self.model_usages.append(reply.usage)
        clarified = [candidate.get("label", "") for turn in history for item in turn.get("clarifications", [])
                     for candidate in item.get("candidates", [])]
        try:
            planned = validate(reply.value, self.request.question, clarified, self.run.limits.max_logical_depth)
        except AnalysisInvalid as error:
            log_event(LOG, "the goal analysis did not satisfy the plan contract", logging.WARNING,
                      run_id=self.run.run_id, problem=str(error))
            return "fail"
        self._register(planned)
        self._checkpoint(force=True)
        return "judge"

    def _selection(self):
        options = self.request.model_options
        return options.model_selection if options and options.model_selection else None

    def _model_call(self, structured: bool, task: TaskType, documents, system: str, payload: dict):
        """8.2 at the model-call boundary. The token limit counts input and output: the input is estimated
        (`_input_tokens`), the call is refused when it alone uses up the remaining tokens, and the output is capped
        at what is left (`max_tokens`); the call also waits no longer than the run's remaining time. One call and
        the remaining tokens are reserved before it starts and settled once with the tokens the provider counted
        (none for a failed call). None: nothing was called (the limit or the time is used up)."""
        tokens = self.budget.remaining("max_model_tokens")
        output = tokens - self._input_tokens(system, payload)
        end = self.run.limits.max_wall_time_ms if task == TaskType.ANSWER_GENERATION else self._exploration_ms()
        seconds = (end - self._elapsed_ms()) / 1000
        if output <= 0 or seconds <= 0 or not self.budget.reserve(max_model_calls=1, max_model_tokens=tokens):
            self.limit_hit = True
            return None
        call = self.deps.caller.json if structured else self.deps.caller.text
        try:
            reply = call(task, self.context.data_policy, self._selection(), documents, system, payload,
                         max_tokens=output, timeout=seconds)
        except AgentModelError as error:
            self.budget.settle({"max_model_tokens": 0}, max_model_calls=1, max_model_tokens=tokens)
            # The operator's only trace of a missing or failing model (no default model for the task, provider
            # down): the task and the error code, never the content sent.
            details = error.error.details or {}
            log_event(LOG, "model call failed", logging.WARNING, run_id=self.run.run_id, task=task.value,
                      error_code=error.error.code, status=details.get("status"))
            raise
        self.budget.settle({"max_model_tokens": reply.tokens}, max_model_calls=1, max_model_tokens=tokens)
        if reply.prompt_tokens:
            measured = self.deps.caller.input_bytes(system, payload) / reply.prompt_tokens
            self.bytes_per_token = min(self.bytes_per_token or measured, measured)
        return reply

    def _input_tokens(self, system: str, payload: dict) -> int:
        """The input tokens of a call, from above: its UTF-8 bytes (a token covers at least one byte), or the
        fewest bytes per token measured on this run's earlier calls when the provider reported them."""
        size = self.deps.caller.input_bytes(system, payload)
        return size if not self.bytes_per_token else int(size / max(1.0, self.bytes_per_token)) + 1

    def _scope_conditions(self) -> list[Condition]:
        scope = self.request.requested_scope
        found = []
        for kind, label, values in (("document", "documents", scope.document_ids),
                                    ("target_set", "collections", scope.collection_ids),
                                    ("other", "tags", scope.tags)):
            if values is not None:
                found.append(Condition(condition_id=f"scope-{label}", kind=kind, value=",".join(values),
                                       origin="user_explicit", confirmed=True))
        pages = physical_pdf_pages(self.request.question)
        if pages:
            found.append(Condition(condition_id="pdf-pages", kind="other", value="PDF " + ",".join(map(str, pages)),
                                   origin="user_explicit", confirmed=True))
        return found

    def _register(self, planned: list[PlannedGoal]) -> None:
        ids: dict[str, GoalId] = {}
        pages = physical_pdf_pages(self.request.question)
        remaining = list(planned)
        while remaining:  # parents and prerequisites first (validated acyclic)
            ready = [goal for goal in remaining if (goal.parent is None or goal.parent in ids)
                     and all(ref in ids for ref in goal.depends_on)]
            for goal in ready:
                remaining.remove(goal)
                if pages:
                    goal.page_range = (min(pages), max(pages))
                conditions = [Condition(condition_id=f"c{index + 1}", **condition)
                              for index, condition in enumerate(goal.conditions)]
                if goal.parent is None:
                    conditions = self._scope_conditions() + conditions
                options = (goal.ambiguity or {}).get("options", [])
                conditions += [Condition(condition_id=f"amb{index + 1}", kind=option["condition_kind"],
                                         value=option["label"], origin="inferred", confirmed=False)
                               for index, option in enumerate(options)]
                created = self.ledger.add_goal(parent=ids.get(goal.parent) if goal.parent else None,
                                               goal_type=goal.goal_type, required=goal.required,
                                               statement=goal.statement, conditions=conditions,
                                               depends_on=[ids[ref] for ref in goal.depends_on], change="registered")
                ids[goal.ref] = created.goal_id
                if goal.ambiguity:
                    self.ledger.update_goal(created.goal_id, candidates=[
                        GoalCandidate(description=option["label"], element_refs=[])
                        for option in options])
                    self.ledger.record_change(created.goal_id, "ambiguity", goal.ambiguity["question"],
                                              [created.goal_id])
                inputs = [CheckInput(from_goal=ids[link["from_goal"]], output_key="result",
                                     output_field=link["output_field"], input_field=link["input_field"])
                          for link in goal.inputs]
                checks = checks_for(goal, inputs)
                if not checks:
                    continue
                requirement = self.ledger.add_requirement(created.goal_id, goal.statement, strictness(goal))
                for check_type, parameters in checks:
                    self.ledger.add_check(requirement.requirement_id, check_type, parameters)

    # --- recovery ---------------------------------------------------------------------------------------

    def _recover_actions(self) -> None:
        """8.6: a `running` action with a saved result gets that result; without one it is `failed`."""
        for action in list(self.ledger.actions.values()):
            if action.status != "running":
                continue
            if action.tool == "internal" or action.tool_call_id is None:
                self.ledger.update_action(action.action_id, status="failed", progress=False)
                self._fail_checks(action.check_ids)
                continue
            stored = self.deps.runs.get_tool_result(self.run.run_id, action.tool_call_id)
            if stored is None:
                self.ledger.update_action(action.action_id, status="failed", progress=False)
                self._fail_checks(action.check_ids)
                continue
            executed = self.deps.executor.rehydrate(action.tool, action.input, stored, self._scope())
            self._apply(action.action_id, executed)
        self._checkpoint()

    def _fail_checks(self, check_ids: list[CheckId]) -> None:
        for check_id in check_ids:
            check = self.ledger.checks.get(check_id)
            if check is not None and check.state == CheckState.RUNNING:
                self.ledger.update_check(check_id, state=CheckState.FAILED)

    # --- judge ------------------------------------------------------------------------------------------

    def _documents_in_use(self) -> set[DocumentId]:
        found: set[DocumentId] = set()
        for item in self.ledger.evidence.values():
            found |= set(item.evidence_ref.document_ids)
            for inner in item.evidence_ref.inputs or ():
                found |= set(inner.document_ids)
        for requirement in self.ledger.requirements.values():
            if requirement.relevant_source is not None:
                found |= {item.document_id for item in requirement.relevant_source.ranges}
        return found

    def _refresh_access(self) -> None:
        """Current access of every document the run uses (4.4, 4.9); evidence of inaccessible documents is no
        longer valid (7.6). A document excluded once stays excluded for the rest of the run, even if it becomes
        accessible again (4.4 우선 규칙): the exclusions accumulate in the ledger."""
        facts = Facts(self.deps.documents)
        newly = sorted(doc for doc in self._documents_in_use() - self.excluded
                       if not accessible(self.context, facts, [doc]))
        if newly:
            self.ledger.excluded += newly
            self.excluded = set(self.ledger.excluded)
        self.valid = set()
        for evidence_id, item in self.ledger.evidence.items():
            documents = set(item.evidence_ref.document_ids)
            for inner in item.evidence_ref.inputs or ():
                documents |= set(inner.document_ids)
            if not documents & self.excluded and evidence_id not in self.withheld:
                self.valid.add(evidence_id)

    def _reprovide(self) -> None:
        """8.5 (2) right before answer assembly: every saved tool result is rebuilt and passes the common
        provision (4.9) again with current values (`ToolExecutor.rehydrate`; for a verified empty result the ranges
        its calls completed). Evidence no call provides any more is withheld for the rest of the run; what depends on it is
        then invalidated by the judgment (7.6)."""
        self.call_evidence.clear()
        self.result_content.clear()
        provided = {evidence_id for action in self.ledger.actions.values()
                    if action.tool != "internal" and action.tool_call_id
                    for evidence_id in self._evidence_of_call(action.tool_call_id)}
        self.withheld |= {evidence_id for evidence_id, item in self.ledger.evidence.items()
                          if item.tool_call_id and evidence_id not in provided}
        # A verified empty result rests on the content its calls checked: it is rebuilt from those saved calls and
        # checked the same way (`ToolExecutor.still_empty`).
        self.withheld |= {evidence_id for evidence_id, item in self.ledger.evidence.items()
                          if item.evidence_ref.check_result is not None
                          and not self._empty_holds(item.evidence_ref.check_result)}

    def _empty_holds(self, result) -> bool:
        calls = []
        for call_id in result.tool_call_ids:
            action = next((item for item in self.ledger.actions.values() if item.tool_call_id == call_id), None)
            stored = self.deps.runs.get_tool_result(self.run.run_id, call_id) if action else None
            if stored is None:
                return False
            calls.append((action.tool, action.input, stored))
        return self.deps.executor.still_empty(calls, list(result.checked_ranges), self._scope())

    def _invalidate(self) -> None:
        """7.6: results over excluded documents and results built on invalid evidence are re-done."""
        for check in list(self.ledger.checks.values()):
            touched = False
            if check.performed is not None:
                ranges = [*check.performed.target_ranges, *check.performed.completed_ranges]
                touched = any(getattr(item, "document_id", None) in self.excluded for item in ranges)
            evidence_inputs = self._evidence_in_input(check)
            if evidence_inputs and not evidence_inputs <= self.valid:
                touched = True
            if set(check.tool_call_ids) & self.stale_calls:
                touched = True
            if not touched or check.state == CheckState.PENDING:
                continue
            model_input = check.check_type in (CheckType.STRUCTURED_QUERY, CheckType.CALCULATION,
                                               CheckType.CONTENT_READ, CheckType.RELATION_LOOKUP)
            self.ledger.checks[check.check_id] = check.model_copy(update={
                "state": CheckState.PENDING, "performed": None, "tool_call_ids": [],
                "parameters": check.parameters.model_copy(update={"tool_input": None}) if model_input
                else check.parameters})
        for requirement in list(self.ledger.requirements.values()):
            source = requirement.relevant_source
            if source is not None and any(item.document_id in self.excluded for item in source.ranges):
                kept = [item for item in source.ranges if item.document_id not in self.excluded]
                self.ledger.update_requirement(requirement.requirement_id,
                                               relevant_source=source.model_copy(update={"ranges": kept}))

    def _evidence_in_input(self, check: Check, tool_input: dict | None = None) -> set[EvidenceId]:
        """The ledger evidence a calculation's operands use: evidence operands and the results of the query calls
        they name (6.8)."""
        found: set[EvidenceId] = set()
        tool_input = check.parameters.tool_input if tool_input is None else tool_input
        for operand in (tool_input or {}).get("operands", []) if isinstance(tool_input, dict) else []:
            source = operand.get("source", {})
            if "evidence_id" in source:
                found.add(source["evidence_id"])
            if isinstance(source.get("query_result"), dict):
                call_id = source["query_result"].get("tool_call_id")
                found |= set(self._evidence_of_call(call_id)) if call_id else set()
        return found

    def _premise_lost(self, check: Check, action: Action) -> bool:
        """7.6: the call's input was built from a premise that no longer holds — a prerequisite goal output the
        check takes (`Check.parameters.inputs`) is no longer satisfied or no longer gives the same terms, or an
        operand's evidence or query result is no longer valid."""
        if check.parameters.inputs:
            if check.check_type in (CheckType.RANKED_SEARCH, CheckType.TARGET_IDENTIFICATION):
                rebuilt, _ = rule_input(self.ledger, check, self.request, self.deps.settings, self.excluded)
                if rebuilt is None or rebuilt.get("query") != action.input.get("query"):
                    return True
            elif not prerequisite_values(self.ledger, check)[2]:
                return True
        operands = self._evidence_in_input(check, action.input) if check.check_type == CheckType.CALCULATION \
            else set()
        return any(evidence_id not in self.valid or not self._supporting(evidence_id) for evidence_id in operands)

    def _supporting(self, evidence_id: EvidenceId) -> bool:
        return any(entry.stance == Stance.SUPPORTS and entry.superseded_by is None
                   for entry in self.ledger.evidence[evidence_id].assessments)

    def _drop_stale(self) -> bool:
        """7.6 직접·간접 의존: a call whose premise was lost is stale. The judgments its results got for the
        requirements it served are withdrawn — unless a call that still holds brought the same evidence for that
        requirement (independent evidence is kept) — and its checks are re-done (`_invalidate`). A verified empty
        result over a stale call loses its judgment too. True when a judgment was withdrawn, so the goals built on
        it are judged again."""
        stale: set[str] = set()
        serving: dict = {}
        for action in self.ledger.actions.values():
            if action.tool == "internal" or action.tool_call_id is None:
                continue
            checks = [self.ledger.checks[check_id] for check_id in action.check_ids if check_id in self.ledger.checks]
            if any(self._premise_lost(check, action) for check in checks):
                stale.add(action.tool_call_id)
            for check in checks:
                serving.setdefault(check.requirement_id, set()).add(action.tool_call_id)
        self.stale_calls = stale
        withdrawn = False
        for requirement_id, calls in serving.items():
            live = {evidence_id for call_id in calls - stale for evidence_id in self._evidence_of_call(call_id)}
            for call_id in calls & stale:
                for evidence_id in self._evidence_of_call(call_id):
                    if evidence_id not in live:
                        withdrawn |= self.ledger.withdraw(evidence_id, requirement_id)
        for evidence_id, item in list(self.ledger.evidence.items()):
            result = item.evidence_ref.check_result
            if result is not None and set(result.tool_call_ids) & stale:
                for entry in list(item.assessments):
                    withdrawn |= self.ledger.withdraw(evidence_id, entry.requirement_id)
        return withdrawn

    def _evidence_of_call(self, call_id: str) -> list[EvidenceId]:
        """The ledger evidence a tool call returned (an element another call brought first is the same
        evidence, so this is kept per call; after a restart it is rebuilt from the saved result)."""
        if call_id not in self.call_evidence:
            found: list[EvidenceId] = []
            action = next((item for item in self.ledger.actions.values() if item.tool_call_id == call_id), None)
            stored = self.deps.runs.get_tool_result(self.run.run_id, call_id) if action else None
            if action is not None and stored is not None:
                hashes = {item.evidence_ref.content_hash: evidence_id
                          for evidence_id, item in self.ledger.evidence.items()}
                executed = self.deps.executor.rehydrate(action.tool, action.input, stored, self._scope())
                self._keep_content(executed, action.input)
                found = [hashes[item.evidence.content_hash] for item in executed.items
                         if item.evidence is not None and item.evidence.content_hash in hashes]
            self.call_evidence[call_id] = found
        return self.call_evidence[call_id]

    def _keep_content(self, executed: Executed, tool_input: dict) -> None:
        """The agent's reading of a derived result: the item content with every row of the saved output
        (the view caps them; `result_view`)."""
        output = executed.result.output if executed.result.tool == ToolName.QUERY else None
        for item in executed.items:
            if item.evidence is not None and item.evidence.kind in ("query_result", "calculation"):
                self.result_content[item.evidence.content_hash] = full_content(item.content, output)
            elif item.evidence is not None and "relation" in item.content and "context_of" in item.content:
                # boundary context (5.4): the model is told it is no match and that the connection is unconfirmed
                self.result_content[item.evidence.content_hash] = {
                    key: item.content[key] for key in ("relation", "side", "context_of")}

    def _content_of(self, evidence_id: EvidenceId) -> dict | None:
        """The content of a `query`/`calculate` result as the executor rebuilds it from the immutable saved tool
        result (`Item.content`): the binding of its values to group keys, bucket
        labels and rows, which `EvidenceRef.values` alone does not keep (9.4, plan A-08)."""
        item = self.ledger.evidence.get(evidence_id)
        if item is None:
            return None
        ref = item.evidence_ref
        derived = ref.kind in ("query_result", "calculation")
        span = ref.element_ref is not None and ref.element_ref.range is not None \
            and ref.element_ref.range.kind == "char_span"  # what a boundary context item is
        if not derived and not span:
            return None
        call_id = ref.tool_call_id if derived else item.tool_call_id
        if ref.content_hash not in self.result_content and call_id:
            self.call_evidence.pop(call_id, None)
            self._evidence_of_call(call_id)
        return self.result_content.get(ref.content_hash) if derived else self.result_content.setdefault(
            ref.content_hash, None)

    def _requirement_evidence(self, requirement_id) -> list[EvidenceId]:
        """Evidence the requirement's own checks brought: search candidates and the structured results the code
        did not confirm (those wait for the model's judgment like candidates, 8.4)."""
        found: list[EvidenceId] = []
        for check in self.ledger.checks_of(requirement_id):
            if check.check_type not in SEARCHING and not source_read(check) and (
                    check.check_type not in STRUCTURED or check.state in UNSETTLED_CHECK):
                continue
            for call_id in check.tool_call_ids:
                found += [item for item in self._evidence_of_call(call_id) if item not in found]
        return found

    def _candidates(self) -> dict[EvidenceId, list]:
        """Valid evidence a requirement's searches brought that has no judgment for it yet."""
        found: dict[EvidenceId, list] = {}
        for requirement in self.ledger.requirements.values():
            if self.ledger.goals[requirement.goal_id].verdict in TERMINAL_VERDICTS and requirement.goal_id \
                    not in self.reopened:
                continue
            for evidence_id in self._requirement_evidence(requirement.requirement_id):
                item = self.ledger.evidence[evidence_id]
                if evidence_id in self.valid and item.evidence_ref.kind in ("element", *DERIVED_KINDS) \
                        and self.ledger.stance(evidence_id, requirement.requirement_id) is None:
                    found.setdefault(evidence_id, [])
                    if requirement.requirement_id not in found[evidence_id]:
                        found[evidence_id].append(requirement.requirement_id)
        return found

    def _ambiguity_holds(self, goal) -> bool:
        return ambiguity_holds(self.ledger, goal, self._goal_evidence(goal.goal_id) & self.valid,
                               settled=self.settled)

    def _goal_evidence(self, goal_id: GoalId) -> set[EvidenceId]:
        return {evidence_id for requirement in self.ledger.requirements_of(goal_id)
                for evidence_id in self._requirement_evidence(requirement.requirement_id)}

    def _maintain_judgment_checks(self, candidates: dict[EvidenceId, list]) -> None:
        waiting = {requirement_id for requirements in candidates.values() for requirement_id in requirements}
        for requirement in list(self.ledger.requirements.values()):
            checks = self.ledger.checks_of(requirement.requirement_id, CheckType.CANDIDATE_JUDGMENT)
            if requirement.requirement_id in waiting:
                if not checks:
                    self.ledger.add_check(requirement.requirement_id, CheckType.CANDIDATE_JUDGMENT, CheckParameters())
                elif checks[-1].state in DONE:
                    self.ledger.checks[checks[-1].check_id] = checks[-1].model_copy(
                        update={"state": CheckState.PENDING})
            elif checks and checks[-1].state in (CheckState.PENDING, CheckState.FAILED):
                self.ledger.update_check(checks[-1].check_id, state=CheckState.RUNNING)
                self.ledger.update_check(checks[-1].check_id, state=CheckState.COMPLETED)

    def _register_substitutes(self) -> None:
        """common.substitute (7.4 rule 3): an exact-match scan that could not complete is replaced by a code scan
        of the stored text over the same range and conditions: the original's conditions and the range it was to
        check (its `PerformedScope.target_ranges`, else the resolved target set). A page condition cannot be
        stated as a scan range, so such a check gets no substitute and stays unsupported/exhausted. The
        substitute counts only when its own `PerformedScope` covers the conditions and the range (`_covers`)."""
        for check in list(self.ledger.checks.values()):
            if check.check_type != CheckType.EXACT_MATCH_SCAN or check.state not in (
                    CheckState.UNSUPPORTED, CheckState.EXHAUSTED):
                continue
            if any(other.substitutes_check_id == check.check_id for other in self.ledger.checks.values()):
                continue
            if page_range_of(check) is not None:
                continue  # a scan range cannot state the page condition: no substitute, the check stays as it is
            scope = list(check.performed.target_ranges) if check.performed and check.performed.target_ranges \
                else None
            self.ledger.add_check(check.requirement_id, CheckType.RANGE_SCAN,
                                  CheckParameters(conditions=check.parameters.conditions,
                                                  terms=check.parameters.terms, scope=scope),
                                  substitutes=check.check_id)

    def _register_source_reads(self) -> None:
        """After an overview read: read directly, as evidence, the source elements each listed entry points at
        (the content of its summary's section, part or chunk that shares the most with the summary; the leading
        content of an outline section), every entry of every document, in reads of at most `ELEMENT_READ_MAX`
        elements. The overview guides what is read; the elements read are what the model judges. They run within
        the run's execution limits; a read the limits leave undone stays open and marks the execution partial.
        Registered once per overview read."""
        for check in list(self.ledger.checks.values()):
            if check.check_type != CheckType.OVERVIEW_READ or check.state != CheckState.COMPLETED:
                continue
            mark = f"sources_of={check.check_id}"
            if any(mark in (item.parameters.conditions or ())
                   for item in self.ledger.checks_of(check.requirement_id, CheckType.CONTENT_READ)):
                continue
            by_document: list[list[ElementRef]] = []
            for call_id in check.tool_call_ids:
                stored = self.deps.runs.get_tool_result(self.run.run_id, call_id) or {}
                for document in (stored.get("output") or {}).get("documents", []):
                    if document["document_id"] in self.excluded:
                        continue
                    refs = [self._source_ref(document, source) for entry in document.get("entries", [])
                            for source in entry.get("sources", [])]
                    by_document.append([ref for ref in refs if ref is not None])
            ordered: list[ElementRef] = []
            while any(by_document):  # the documents in turn, so every document's parts come early
                for refs in by_document:
                    if refs:
                        ordered.append(refs.pop(0))
            for start in range(0, len(ordered), ELEMENT_READ_MAX):
                batch = ordered[start:start + ELEMENT_READ_MAX]
                self.ledger.add_check(check.requirement_id, CheckType.CONTENT_READ, CheckParameters(
                    terms=check.parameters.terms, conditions=[mark], tool_input={
                        "mode": "elements", "element_refs": [ref.to_contract() for ref in batch]}))

    def _source_ref(self, document: dict, source: dict) -> ElementRef | None:
        """The reference of one source range an overview entry points at: an element, or a character span of it."""
        element = self.deps.executor.models.get_element(document["document_id"], document["generation"],
                                                         source["element_id"])
        if element is None:
            return None
        span = source.get("char_span")
        return ElementRef(document_id=element.document_id, generation=element.generation, element_id=element.element_id,
                          element_type=element.element_type, range=ElementRange(
                              kind="char_span", char_span=CharSpan(start=span[0], end=span[1])) if span else None)

    def _discover_documents(self) -> None:
        """A goal about whole documents over a large scope finds its documents through their overviews first: a
        search of the `document_overview` representations (the document discovery path, apart from fact search)
        whose results only choose the documents to read; they are context, never evidence. Once it settled, the
        overview read gets its documents in rank order (those the plan's own search ranked when the overviews found
        none); with none at all it is set aside."""
        for check in list(self.ledger.checks.values()):
            if check.check_type != CheckType.OVERVIEW_READ or check.necessity != "required" \
                    or check.state != CheckState.PENDING or check.parameters.tool_input is not None:
                continue
            source = self.ledger.requirements[check.requirement_id].relevant_source
            targets = sorted({item.document_id for item in source.ranges} - self.excluded) if source else []
            if len(targets) <= OVERVIEW_DOCUMENTS:
                continue
            named = self.request.requested_scope.document_ids
            if named is not None:
                # Documents the user named are all read, in their order, `OVERVIEW_DOCUMENTS` per read (a limit of one
                # tool call, not of the question); reads the run's limits leave undone stay open in the coverage.
                ordered = [document_id for document_id in dict.fromkeys(named) if document_id in targets]
                batches = [ordered[start:start + OVERVIEW_DOCUMENTS]
                           for start in range(0, len(ordered), OVERVIEW_DOCUMENTS)]
                self.ledger.checks[check.check_id] = check.model_copy(update={"parameters": check.parameters.model_copy(
                    update={"tool_input": {"mode": "overview", "document_ids": batches[0]}})})
                for batch in batches[1:]:
                    self.ledger.add_check(check.requirement_id, CheckType.OVERVIEW_READ, CheckParameters(
                        terms=check.parameters.terms, tool_input={"mode": "overview", "document_ids": batch}))
                continue
            searches = self.ledger.checks_of(check.requirement_id, CheckType.RANKED_SEARCH)
            found = next((item for item in searches if discovery(item)), None)
            planned = min((item for item in searches if not discovery(item)), key=lambda item: item.sequence,
                          default=None)
            if found is None:
                terms = planned.parameters.terms if planned is not None else check.parameters.terms
                self.ledger.add_check(check.requirement_id, CheckType.RANKED_SEARCH,
                                      CheckParameters(terms=terms, conditions=[DISCOVERY]))
                continue
            if found.state not in SETTLED_SEARCH:
                continue
            documents = self._searched_documents(found, targets)
            if not documents and planned is not None:
                if planned.state not in SETTLED_SEARCH:
                    continue
                documents = self._searched_documents(planned, targets)
            if documents:
                self.ledger.checks[check.check_id] = check.model_copy(update={"parameters": check.parameters.model_copy(
                    update={"tool_input": {"mode": "overview", "document_ids": documents[:OVERVIEW_DOCUMENTS]}})})
            else:
                self.ledger.checks[check.check_id] = check.model_copy(update={
                    "necessity": "not_applicable", "not_applicable_reason": "no document found to read the overview of"})

    def _searched_documents(self, check: Check, targets: list[str]) -> list[str]:
        """The documents a search returned, in rank order, read from its saved results (the ledger keeps an element
        under the call that brought it first, so it cannot tell the order of a later search)."""
        documents: list[str] = []
        for call_id in check.tool_call_ids:
            stored = self.deps.runs.get_tool_result(self.run.run_id, call_id) or {}
            for hit in ((stored.get("output") or {}).get("hits") or {}).get("items", []):
                document_id = hit["element_ref"]["document_id"]
                if document_id in targets and document_id not in documents:
                    documents.append(document_id)
        return documents

    def _settle_overview_checks(self) -> None:
        """An overview read with nothing to read (every target excluded) is set aside (`not_applicable`: there is
        nothing to check). One that failed stays failed: what it was to open is not checked, and the execution
        coverage says so."""
        for check in list(self.ledger.checks.values()):
            if check.check_type != CheckType.OVERVIEW_READ or check.necessity != "required":
                continue
            if check.state == CheckState.PENDING and check.parameters.tool_input is None \
                    and overview_targets(self.ledger, check, self.excluded) == []:
                self.ledger.checks[check.check_id] = check.model_copy(update={
                    "necessity": "not_applicable", "not_applicable_reason": "no document to read the overview of"})

    def _covers(self, check: Check, performed) -> bool:
        """The substitute scan checked the replaced check's conditions over its whole range."""
        expected = sorted(json.dumps(json.loads(text), sort_keys=True) for text in match_conditions(check))
        done = sorted(json.dumps(json.loads(text), sort_keys=True) for text in performed.conditions)
        scope = [item for item in substitute_scope(self.ledger, check) or () if item.document_id not in self.excluded]
        return bool(expected) and set(expected) <= set(done) and bool(scope) and all(
            item in performed.completed_ranges for item in scope)

    def _relevant_source(self, requirement) -> RelevantSource | None:
        source = requirement.relevant_source
        if source is None:
            return None
        structured = self.ledger.checks_of(requirement.requirement_id, CheckType.STRUCTURED_QUERY)
        target = next((check.parameters.tool_input.get("target") for check in structured
                       if check.parameters.tool_input), None)
        if target is not None:
            narrowed = [item for item in source.ranges if item.document_id == target["document_id"]]
            return source.model_copy(update={"ranges": narrowed})
        return source

    def _judge_state(self) -> bool:
        """Re-judge everything from the current ledger and current access. True when a goal changed. Results
        built on a premise the judgment just invalidated are dropped and everything is judged again, until no
        further result depends on an invalid premise (7.6 직접·간접 의존)."""
        self._refresh_access()
        changed = False
        for _ in range(len(self.ledger.actions) + 1):
            self._invalidate()
            self._register_substitutes()
            self._discover_documents()
            self._register_source_reads()
            self._settle_overview_checks()
            self._maintain_judgment_checks(self._candidates())
            changed |= self._rejudge()
            if not self._drop_stale():
                break
        return changed

    def _rejudge(self) -> bool:
        facts = self._source_facts()
        changed = False
        for requirement in list(self.ledger.requirements.values()):
            checks = self.ledger.checks_of(requirement.requirement_id)
            goal = self.ledger.goals[requirement.goal_id]
            coverage = requirement.coverage.model_copy(update={
                "scope": scope_of(checks, self._ambiguity_holds(goal)),
                "source_processing": source_processing_of(self._relevant_source(requirement), checks, facts),
                "execution": execution_of(checks, limit_exhausted=self.limit_hit)})
            requirement = self.ledger.update_requirement(requirement.requirement_id, coverage=coverage)
            status = requirement_status(self.ledger, requirement, self.valid)
            self.ledger.update_requirement(
                requirement.requirement_id, status=status,
                evidence_ids=stances(self.ledger, requirement, self.valid, Stance.SUPPORTS),
                counter_evidence_ids=stances(self.ledger, requirement, self.valid, Stance.REFUTES))
        for goal in list(self.ledger.goals.values()):
            verdict = goal_verdict(self.ledger, goal, self.valid, settled=self.settled,
                                   evidence=self._goal_evidence(goal.goal_id) & self.valid)
            if goal.goal_id in self.reopened and verdict == GoalVerdict.SATISFIED:
                verdict = GoalVerdict.INSUFFICIENT
            outputs = goal_outputs(self.ledger, goal, self.valid) if verdict == GoalVerdict.SATISFIED else []
            if verdict != goal.verdict:
                changed = True
                if goal.verdict in TERMINAL_VERDICTS and verdict not in TERMINAL_VERDICTS:
                    self.ledger.record_change(goal.goal_id, "reopened", f"verdict {goal.verdict.value} changed",
                                              [goal.goal_id])
            self.ledger.update_goal(goal.goal_id, verdict=verdict, outputs=outputs,
                                    **({"verdict_reason": verdict.value} if verdict != GoalVerdict.PENDING else {}))
        return changed

    def _judge(self) -> str:
        self._judge_state()
        self._checkpoint()
        self._coverage_events()
        if self._over_time():
            self.limit_hit = True
            return self._stop(StopReason.LIMIT_EXHAUSTED)
        if all(goal.verdict in TERMINAL_VERDICTS for goal in self.ledger.required_goals()):
            return self._stop(StopReason.GOALS_RESOLVED)
        return "select"

    def _coverage_events(self) -> None:
        for requirement in self.ledger.requirements.values():
            data = {"requirement_id": requirement.requirement_id, "coverage": requirement.coverage.to_contract()}
            key = canonical_hash(data)
            if self.coverage_sent.get(requirement.requirement_id) != key:
                self.coverage_sent[requirement.requirement_id] = key
                self._event("run.coverage", data, f"coverage:{requirement.requirement_id}:{key}")

    def _stop(self, reason: StopReason) -> str:
        self.stop_reason = reason
        return "answer"

    # --- select and assist ------------------------------------------------------------------------------

    def _select(self) -> str:
        selection = select(self.ledger, self.request, self.deps.settings, self.excluded)
        for check_id in selection.exhausted_checks:
            # A source read whose identical action already failed for good can never run: it is failed, so it does
            # not keep its goal open (`judgment.exploring_document`) and still shows as unchecked in the coverage.
            check = self.ledger.checks[check_id]
            if source_read(check) and check.state == CheckState.PENDING:
                # never run again, never set aside: it stays a failed check of the requirement (unchecked range)
                self.ledger.checks[check_id] = check.model_copy(update={"state": CheckState.FAILED})
        reopened, self.reopened = set(self.reopened), set()
        if selection.shared:
            for action_id, check_id in selection.shared:
                self._share(action_id, check_id)
            self._checkpoint()
            return "judge"
        if selection.actions:
            self.pending.batch = selection.actions
            return "execute"
        assist = self._assist_need(selection.needs, reopened)
        if assist is not None:
            return "assist"
        if not self.settled:
            self.settled = True  # no more exploration: unresolved ambiguities become verdicts
            return "judge"
        if selection.exhausted_fingerprints:
            return self._stop(StopReason.CYCLE_DETECTED)
        return self._stop(StopReason.NO_EXECUTABLE_ACTION)

    def _assist_need(self, needs: list[CheckId], reopened: set[GoalId] = frozenset()) -> str | None:
        candidates = self._candidates()
        open_checks = [check_id for check_id in needs if self.ledger.checks[check_id].check_type
                       != CheckType.CANDIDATE_JUDGMENT]
        if candidates:
            reason = "candidate_judgment"
        elif open_checks:
            reason = "semantic_resolution"
        else:
            unresolved = [requirement for requirement in self.ledger.requirements.values()
                          if (self.ledger.goals[requirement.goal_id].verdict not in TERMINAL_VERDICTS
                              and requirement.status != RequirementStatus.SATISFIED)
                          or requirement.goal_id in reopened]
            if not unresolved:
                return None
            searched = any(check.check_type == CheckType.RANKED_SEARCH and check.state in DONE
                           for requirement in unresolved for check in self.ledger.checks_of(requirement.requirement_id))
            reason = "new_search_terms" if searched else "no_applicable_rule"
            self.pending.assist_requirements = [item.requirement_id for item in unresolved]
        requirements = sorted({item for values in candidates.values() for item in values}
                              | {self.ledger.checks[check_id].requirement_id for check_id in open_checks}
                              | set(self.pending.assist_requirements if reason in ("new_search_terms",
                                                                                   "no_applicable_rule") else ()),
                              key=lambda item: int(item[1:]))
        # Proposals the last assist call had refused are given back for correction (`assist.build`): each round
        # with refusals is a new attempt, up to `MAX_INPUT_CORRECTIONS`, inside the run's model-call limits.
        correction = self._corrections if self._assist_rejected and self._corrections <= MAX_INPUT_CORRECTIONS else 0
        mark = canonical_hash({"reason": reason, "candidates": sorted(candidates), "checks": open_checks,
                               "requirements": requirements, "excluded": sorted(self.excluded),
                               "correction": correction})
        tried = [action for action in self.ledger.actions.values() if action.fingerprint == mark]
        if any(action.status == "succeeded" for action in tried) or len(tried) > \
                self.run.limits.max_retries_per_action:
            return None
        self.pending.assist_reason = reason
        self.pending.assist_requirements = requirements
        self.pending.assist_checks = open_checks
        self.pending.batch = []
        self.pending.assist_mark = mark
        self.pending.assist_candidates = candidates
        return reason

    def _assist(self) -> str:
        reason = self.pending.assist_reason
        requirements = self.pending.assist_requirements
        candidates = dict(self.pending.assist_candidates)
        open_checks = self.pending.assist_checks
        check_ids = [check.check_id for requirement_id in requirements
                     for check in self.ledger.checks_of(requirement_id, CheckType.CANDIDATE_JUDGMENT)
                     if check.state in (CheckState.PENDING, CheckState.FAILED)] or list(open_checks) or [
            check.check_id for requirement_id in requirements
            for check in self.ledger.checks_of(requirement_id)][:1]
        if not check_ids:
            return self._stop(StopReason.NO_EXECUTABLE_ACTION)
        if self.budget.remaining("max_model_calls") < 1 or self.budget.remaining("max_model_tokens") < 1 \
                or self._over_time() or not self.budget.reserve(max_actions=1):
            self.limit_hit = True
            return self._stop(StopReason.LIMIT_EXHAUSTED)
        plan = assist_module.build(self.ledger, reason, self.request.question, requirements, candidates, open_checks,
                                   self.valid, self.budget.remaining_limits(), self.deps.settings.view_budget_bytes,
                                   self._content_of, rejected=self._assist_rejected,
                                   cards=lambda refs: self.deps.executor.table_cards(self._scope(), refs,
                                                                                    self.request.question))
        action_id = self.ledger.new_action_id()
        self.ledger.put_action(Action(
            action_id=action_id, check_ids=check_ids, tool="internal", internal_kind="model_judgment",
            input=plan.request.to_contract(), fingerprint=self.pending.assist_mark, selected_by="rule",
            rule_id=f"assist.{reason}", batch_id=f"B{action_id}", status="running", attempt_count=1,
            tool_call_id=None, progress=None, model_usages=[]))
        for check_id in check_ids:
            check = self.ledger.checks[check_id]
            if check.check_type == CheckType.CANDIDATE_JUDGMENT and check.state != CheckState.RUNNING:
                self.ledger.update_check(check_id, state=CheckState.RUNNING)
        self._checkpoint()
        before = self._progress_signature()
        try:
            reply = self._model_call(True, TaskType.AGENT_REASONING, plan.documents, assist_module.SYSTEM,
                                     plan.payload)
        except AgentModelError:
            reply = False
        self.budget.settle(max_actions=1)
        if not reply:
            self.ledger.update_action(action_id, status="failed", progress=False)
            self._fail_checks(check_ids)
            self._checkpoint()
            self._action_event(action_id)
            if reply is None:
                return self._stop(StopReason.LIMIT_EXHAUSTED)
            return "judge"  # 8.7: the code continues with what it can do
        response = assist_module.parse(reply.value, plan, self.ledger, self.valid)
        self._assist_rejected = plan.rejected  # given back to the next assist call to correct
        self._reopened = False
        if plan.rejected:
            self._corrections += 1
        proposed = reply.value.get("proposed_actions") if isinstance(reply.value, dict) else None
        log_event(LOG, "assist round judged", run_id=self.run.run_id, action_id=action_id, reason=reason,
                  judgments=len(response.judgments) if response else 0,
                  proposed=len(proposed) if isinstance(proposed, list) else 0,
                  accepted=len(response.proposed_actions) if response else 0)
        if response is not None:
            self._apply_assist(response, plan)
        waiting = {item for values in self._candidates().values() for item in values}
        for check_id in check_ids:
            check = self.ledger.checks[check_id]
            if check.state == CheckState.RUNNING:
                judged = check.check_type == CheckType.CANDIDATE_JUDGMENT and check.requirement_id not in waiting
                self.ledger.update_check(check_id, state=CheckState.COMPLETED if judged else CheckState.FAILED)
        progress = self._progress_signature() != before
        self.ledger.update_action(action_id, status="succeeded" if response is not None else "failed",
                                  progress=progress, model_usages=[reply.usage])
        self._after_batch(progress)
        self._checkpoint()
        self._action_event(action_id)
        if self.stop_reason is not None:
            return "answer"
        return "judge"

    def _apply_assist(self, response, plan) -> None:
        for judgment in response.judgments:
            self.ledger.assess(judgment.evidence_id, judgment.requirement_id, judgment.stance, "model",
                               judgment.reason[:500])
        for proposal in response.proposed_actions:
            check = self.ledger.checks[proposal.check_id]
            if check.state in (CheckState.PENDING, CheckState.FAILED) and not check.parameters.tool_input:
                self.ledger.checks[check.check_id] = check.model_copy(update={
                    "state": CheckState.PENDING,
                    "parameters": check.parameters.model_copy(update={"tool_input": proposal.input})})
        for requirement_id in plan.request.requirement_ids:
            requirement = self.ledger.requirements[requirement_id]
            if not response.proposed_terms or requirement.status == RequirementStatus.SATISFIED:
                continue
            # The document discovery search does not count: the model can still search with new terms.
            if len([item for item in self.ledger.checks_of(requirement_id, CheckType.RANKED_SEARCH)
                    if not discovery(item)]) >= 3:
                continue
            self.ledger.add_check(requirement_id, CheckType.RANKED_SEARCH,
                                  CheckParameters(terms=[" ".join(response.proposed_terms)]))
            self.ledger.record_change(requirement.goal_id, "check added", "assist proposed search terms",
                                      [requirement.goal_id])
        for proposal in response.proposed_requirements:
            goal = self.ledger.goals[proposal.goal_id]
            if goal.verdict in TERMINAL_VERDICTS:
                continue
            requirement = self.ledger.add_requirement(goal.goal_id, proposal.statement, proposal.strictness)
            planned = PlannedGoal(ref=goal.goal_id, parent=None, goal_type=goal.goal_type, required=goal.required,
                                  statement=proposal.statement, conditions=[], depends_on=[],
                                  search_terms=[proposal.statement])
            for check_type, parameters in checks_for(planned, []):
                self.ledger.add_check(requirement.requirement_id, check_type, parameters)
            self.ledger.record_change(goal.goal_id, "requirement added", "assist proposed a requirement",
                                      [goal.goal_id])
        changes = response.plan_changes
        if changes is not None:
            for proposal in changes.goals:
                parent = self.ledger.goals[proposal["parent"]]
                try:
                    goal_type = type(parent.goal_type)(proposal.get("goal_type", "lookup"))
                except ValueError:
                    continue
                if goal_type.value == "out_of_scope" or not isinstance(proposal.get("statement"), str):
                    continue
                if not self._within_depth(parent.goal_id):
                    continue  # the added goal would make the plan deeper than max_logical_depth (7.2)
                child = self.ledger.add_goal(parent=parent.goal_id, goal_type=goal_type,
                                             required=proposal.get("required") is True,
                                             statement=proposal["statement"][:1000], conditions=[], depends_on=[],
                                             change="registered by plan adjustment")
                planned = PlannedGoal(ref=child.goal_id, parent=parent.goal_id, goal_type=goal_type,
                                      required=child.required, statement=child.statement, conditions=[],
                                      depends_on=[], search_terms=[str(term) for term in
                                                                   proposal.get("search_terms", [])][:3])
                requirement = self.ledger.add_requirement(child.goal_id, child.statement, strictness(planned))
                for check_type, parameters in checks_for(planned, []):
                    self.ledger.add_check(requirement.requirement_id, check_type, parameters)
                self.ledger.record_change(parent.goal_id, "plan adjusted", changes.reason[:500],
                                          [parent.goal_id, child.goal_id])

    def _within_depth(self, parent: GoalId) -> bool:
        """A goal added under `parent` keeps the plan within `max_logical_depth`, by the rule of the initial plan
        (`goal_analysis.logical_depths`)."""
        goals = {goal_id: {"parent": goal.parent_goal_id, "depends_on": list(goal.depends_on)}
                 for goal_id, goal in self.ledger.goals.items()}
        goals["__added__"] = {"parent": parent, "depends_on": []}
        try:
            return max(logical_depths(goals).values()) <= self.run.limits.max_logical_depth
        except AnalysisInvalid:
            return False

    # --- execute ----------------------------------------------------------------------------------------

    def _scope(self) -> RunScope:
        explicit = tuple(condition.value for goal in self.ledger.goals.values() for condition in goal.conditions
                         if condition.origin == "user_explicit")
        by_call = {item.tool_call_id: item for item in self.ledger.evidence.values() if item.tool_call_id}
        return RunScope(
            run_id=self.run.run_id, snapshot_id=self.run.snapshot_id, request_context=self.context,
            question=self.request.question, explicit_values=explicit,
            evidence=lambda evidence_id: self.ledger.evidence.get(evidence_id)
            if evidence_id in self.valid else None,
            tool_result=lambda call_id: self.deps.runs.get_tool_result(self.run.run_id, call_id),
            evidence_of_call=lambda call_id: by_call.get(call_id))

    def _next_call_id(self) -> ToolCallId:
        numbers = [int(action.tool_call_id[1:]) for action in self.ledger.actions.values()
                   if action.tool_call_id and action.tool_call_id[1:].isdigit()]
        return ToolCallId(f"T{max(numbers, default=0) + 1}")

    def _execute(self) -> str:
        batch, self.pending.batch = self.pending.batch, []
        batch_id = f"B{len({action.batch_id for action in self.ledger.actions.values()}) + 1}"
        before = self._progress_signature()
        for position, selected in enumerate(batch):
            if self._over_time():
                self.limit_hit = True
                return self._stop(StopReason.LIMIT_EXHAUSTED)
            if selected.tool == "internal":
                self._resolve_scope(selected, batch_id)
                continue
            if _documents_named(selected.input) & self.excluded:
                self._drop_input(selected.check_ids)  # a direct reference to an excluded document (4.4)
                continue
            new = selected.retry_of is None
            if not self.budget.reserve(max_tool_calls=1, **({"max_actions": 1} if new else {})):
                self.limit_hit = True
                self._checkpoint()
                return self._stop(StopReason.LIMIT_EXHAUSTED)
            call_id = self._next_call_id()
            if new:
                action_id = self.ledger.new_action_id()
                # A query plan, calculation operands, a read or relation handle come only from an assist
                # proposal (8.4): that first call is model-selected; its pages and retries follow the rules.
                proposed = selected.rule_id.startswith("tool.") and all(
                    self.ledger.checks[check_id].check_type in MODEL_RESOLVED for check_id in selected.check_ids)
                self.ledger.put_action(Action(
                    action_id=action_id, check_ids=selected.check_ids, tool=ToolName(selected.tool),
                    input=selected.input, fingerprint=selected.fingerprint,
                    selected_by="model" if proposed else "rule",
                    **({} if proposed else {"rule_id": selected.rule_id}), batch_id=batch_id, status="running",
                    attempt_count=1, tool_call_id=call_id, progress=None, model_usages=[]))
            else:
                action_id = selected.retry_of
                previous = self.ledger.actions[action_id]
                self.ledger.update_action(action_id, status="running", attempt_count=previous.attempt_count + 1,
                                          tool_call_id=call_id, batch_id=batch_id)
            for check_id in selected.check_ids:
                check = self.ledger.checks[check_id]
                self.ledger.update_check(check_id, state=CheckState.RUNNING, parameters=check.parameters.model_copy(
                    update={"tool_input": selected.input}))
            self._checkpoint()
            if self._cancel_requested():
                return "cancel"
            # The calls of a batch run one after another: each gets an equal share of the exploration time left, the
            # last one all of what is left, so one slow call cannot leave the others no time (#61).
            left = max(0, self._exploration_ms() - self._elapsed_ms())
            call = ToolCall(tool_call_id=call_id, run_id=self.run.run_id, tool=ToolName(selected.tool),
                            snapshot_id=self.run.snapshot_id, request_context=self.context, action_id=action_id,
                            input=selected.input, deadline_ms=left // (len(batch) - position))
            executed = self.deps.executor.execute(call, self._scope(), self.token)
            self.budget.settle(max_tool_calls=1, **({"max_actions": 1} if new else {}))
            if self._cancel_requested():
                return "cancel"  # 8.5: a result arriving after the cancel request is not applied
            self._apply(action_id, executed)
            self._checkpoint()
            self._action_event(action_id)
        self._after_batch(self._progress_signature() != before)
        self._checkpoint()
        if self.stop_reason is not None:
            return "answer"
        return "judge"

    def _drop_input(self, check_ids: list[CheckId]) -> None:
        """A model-proposed input that names an excluded document is never called; the check waits for a new
        decision over the remaining documents."""
        for check_id in check_ids:
            check = self.ledger.checks[check_id]
            self.ledger.checks[check_id] = check.model_copy(update={
                "state": CheckState.PENDING, "performed": None, "tool_call_ids": [],
                "parameters": check.parameters.model_copy(update={"tool_input": None})})

    def _after_batch(self, progress: bool) -> None:
        self.no_progress = 0 if progress else self.no_progress + 1
        if self.no_progress >= self.deps.settings.no_progress_batches:
            self.stop_reason = StopReason.NO_PROGRESS

    def _question_terms(self, requirement_id) -> set[str]:
        """Terms the goal analysis wrote from the question: those of the requirement's first check of each
        searching method. Terms the model proposed after reading evidence (assist) are left out."""
        first: dict = {}
        for check in self.ledger.checks_of(requirement_id):
            if check.check_type in SEARCHING and check.check_type not in first:
                first[check.check_type] = check
        return {term for check in first.values() for term in (check.parameters.terms or [])}

    def _action_event(self, action_id: str) -> None:
        action = self.ledger.actions[action_id]
        summary = f"{action.tool if action.tool == 'internal' else action.tool.value} {action.status}"
        if action.internal_kind:
            summary += f" ({action.internal_kind})"
        # What the action checks, so a screen can say it in the user's words: the check types and the search terms
        # the goal analysis wrote from the question (`_question_terms`; never terms read from evidence), at most three.
        checks = [self.ledger.checks[check_id] for check_id in action.check_ids if check_id in self.ledger.checks]
        asked = {term for check in checks for term in self._question_terms(check.requirement_id)}
        terms = list(dict.fromkeys(term for check in checks for term in (check.parameters.terms or [])
                                   if term in asked))[:3]
        data = {"action_id": action_id, "tool": action.tool if action.tool == "internal" else action.tool.value,
                "status": action.status, "summary": summary,
                "check_types": sorted({check.check_type.value for check in checks}),
                **({"internal_kind": action.internal_kind} if action.internal_kind else {}),
                **({"terms": terms} if terms else {}),
                **({"rule_id": action.rule_id} if action.rule_id else {})}
        self._event("run.action", data, f"action:{action_id}:{action.attempt_count}:{action.status}")

    def _resolve_scope(self, selected: Selected, batch_id: str) -> None:
        """Internal `scope_resolution` (7.4): the snapshot's documents inside the requested scope (snapshot-time
        collection and tags, 4.4) that the requester can access now. Unpublished ones stay in the range (their
        source processing is unknown) unless the request asks for published documents only."""
        if not self.budget.reserve(max_actions=1):
            self.limit_hit = True
            self.stop_reason = StopReason.LIMIT_EXHAUSTED
            return
        scope = self.request.requested_scope
        facts = Facts(self.deps.documents)
        ranges = []
        for document_id, row in self._source_facts().documents().items():
            visibility = row.visibility
            if scope.document_ids is not None and document_id not in scope.document_ids:
                continue
            if scope.collection_ids is not None and visibility.collection_id not in scope.collection_ids:
                continue
            if scope.tags is not None and not set(scope.tags) & set(visibility.tags):
                continue
            if scope.published_only and visibility.visible_generation is None:
                continue
            if document_id in self.excluded:
                continue
            if not accessible(self.context, facts, [document_id]):
                # 4.4: the target set fixed here is the upper bound; a document left out now is excluded for the
                # rest of the run like one lost later, so a restored one never flows back in
                self.ledger.excluded.append(document_id)
                self.excluded.add(document_id)
                continue
            ranges.append(SourceRange(document_id=document_id))
        action_id = self.ledger.new_action_id()
        self.ledger.put_action(Action(
            action_id=action_id, check_ids=selected.check_ids, tool="internal", internal_kind="scope_resolution",
            input=selected.input, fingerprint=selected.fingerprint, selected_by="rule", rule_id=selected.rule_id,
            batch_id=batch_id, status="succeeded", attempt_count=1, tool_call_id=None, progress=True,
            model_usages=[]))
        self.budget.settle(max_actions=1)
        from indexer.tools.common import performed as performed_scope

        for check_id in selected.check_ids:
            check = self.ledger.checks[check_id]
            requirement = self.ledger.requirements[check.requirement_id]
            structured = bool(self.ledger.checks_of(requirement.requirement_id, CheckType.STRUCTURED_QUERY))
            self.ledger.update_requirement(requirement.requirement_id, relevant_source=RelevantSource(
                ranges=ranges, evidence_kinds=list(TABLE_KINDS if structured else TEXT_KINDS),
                required_properties=[], exclusions=[]))
            self.ledger.update_check(check_id, state=CheckState.RUNNING)
            self.ledger.update_check(check_id, state=CheckState.COMPLETED, performed=performed_scope(
                CheckType.SCOPE_RESOLUTION, conditions=["requested_scope"], target=ranges, completed=ranges,
                exhaustive=True))
        self._checkpoint()
        self._action_event(action_id)

    def _share(self, action_id: str, check_id: CheckId) -> None:
        """8.3 결과 공유: a succeeded action with the same fingerprint serves the check without a new call."""
        action = self.ledger.actions[action_id]
        self.ledger.update_action(action_id, check_ids=[*action.check_ids, check_id])
        stored = self.deps.runs.get_tool_result(self.run.run_id, action.tool_call_id) if action.tool_call_id else None
        if stored is None:
            return
        executed = self.deps.executor.rehydrate(action.tool, action.input, stored, self._scope())
        check = self.ledger.checks[check_id]
        self.ledger.update_check(check_id, state=CheckState.RUNNING,
                                 parameters=check.parameters.model_copy(update={"tool_input": action.input}))
        self._apply_to_check(check_id, executed, action.input)

    # --- recording results ------------------------------------------------------------------------------

    def _apply(self, action_id: str, executed: Executed) -> None:
        action = self.ledger.actions[action_id]
        result = executed.result
        error = getattr(result, "error", None)
        # The operator's trace of each tool call: which tool for which checks, its outcome and, on failure, the
        # error code. The message is for the model and stays out of the log: a tool may name what it refused (a
        # column of a document's table is one of its headings).
        log_event(LOG, "tool action ended", run_id=self.run.run_id, action_id=action_id, tool=action.tool,
                  check_ids=list(action.check_ids), outcome=result.outcome.value,
                  error_code=error.code if error else None)
        for check_id in action.check_ids:
            if check_id in self.ledger.checks:
                self._apply_to_check(check_id, executed, action.input)
        ok = executed.result.outcome in (ToolOutcome.OK, ToolOutcome.EMPTY)
        self.ledger.update_action(action_id, status="succeeded" if ok else "failed", progress=None)

    def _apply_to_check(self, check_id: CheckId, executed: Executed, data: dict) -> None:
        result = executed.result
        self._keep_content(executed, data)
        check = self.ledger.checks[check_id]
        requirement = self.ledger.requirements[check.requirement_id]
        performed = result.performed
        chain_start = not (data or {}).get("cursor")
        if check.check_type in EXHAUSTIVE_CHECK_TYPES and not chain_start and check.performed is not None:
            completed = list(check.performed.completed_ranges)
            for item in performed.completed_ranges:
                if item not in completed:
                    completed.append(item)
            target = check.performed.target_ranges or performed.target_ranges
            performed = performed.model_copy(update={
                "target_ranges": target, "completed_ranges": completed,
                "unprocessed_ranges": [item for item in target if item not in completed],
                "conditions": check.performed.conditions})
        elif check.check_type in EXHAUSTIVE_CHECK_TYPES and not chain_start:
            performed = performed.model_copy(update={"exhaustive": False})
        outcome = result.outcome
        tool_input = dict(data)
        if check.check_type == CheckType.OVERVIEW_READ and outcome == ToolOutcome.PARTIAL \
                and not performed.unprocessed_ranges:
            # Entries withheld at provision (rightly not provided) are just not shown: the read itself is done.
            outcome = ToolOutcome.OK
        if outcome == ToolOutcome.UNSUPPORTED:
            state = CheckState.UNSUPPORTED
        elif outcome in (ToolOutcome.ERROR, ToolOutcome.PARTIAL):
            state = CheckState.FAILED
        elif performed.continuation.has_more:
            state = CheckState.AWAITING_CONTINUATION
            tool_input["cursor"] = performed.continuation.next_cursor
            tool_input.pop("offset", None)
        elif check.check_type in EXHAUSTIVE_CHECK_TYPES or check.check_type == CheckType.CALCULATION:
            # A structured result with an unconfirming warning (a query's or a calculation's) is not a confirmed
            # complete result (6.5, 6.8, 7.3): the check is exhausted, so its result cannot satisfy a requirement.
            whole = check.check_type == CheckType.CALCULATION or (performed.exhaustive
                                                                  and not performed.unprocessed_ranges)
            state = CheckState.COMPLETED if whole and not unconfirmed_warnings(result.output) \
                else CheckState.EXHAUSTED
        else:
            state = CheckState.COMPLETED
        if check.state != CheckState.RUNNING:
            self.ledger.update_check(check_id, state=CheckState.RUNNING)
        self.ledger.update_check(check_id, state=state, tool_call_ids=[*check.tool_call_ids, result.tool_call_id],
                                 performed=performed,
                                 parameters=self.ledger.checks[check_id].parameters.model_copy(
                                     update={"tool_input": tool_input}))
        produced = list(self.call_evidence.get(result.tool_call_id, []))
        for item in executed.items:
            if item.evidence is None or set(item.evidence.document_ids) & self.excluded:
                continue
            evidence, _ = self.ledger.add_evidence(item.evidence, result.tool_call_id)
            if evidence.evidence_id not in produced:
                produced.append(evidence.evidence_id)
            if not item.context_only:
                # The same content found before only as context (a lead: an overview hit, a view's neighbour) is now
                # read for itself: the code's context judgment gives way, so the model judges it as a candidate.
                current = [entry for entry in self.ledger.evidence[evidence.evidence_id].assessments
                           if entry.requirement_id == requirement.requirement_id and entry.superseded_by is None]
                if current and all(entry.judged_by == "code" and entry.stance == Stance.CONTEXT for entry in current):
                    self.ledger.withdraw(evidence.evidence_id, requirement.requirement_id)
            if item.context_only:
                self.ledger.assess(evidence.evidence_id, requirement.requirement_id, Stance.CONTEXT, "code",
                                   "surrounding context")
        self.call_evidence[result.tool_call_id] = produced
        if check.check_type in STRUCTURED and self._confirmed_result(check_id, state, result.outcome, tool_input):
            for call_id in self.ledger.checks[check_id].tool_call_ids:
                for evidence_id in self._evidence_of_call(call_id):
                    if self.ledger.evidence[evidence_id].evidence_ref.kind in DERIVED_KINDS:
                        self.ledger.assess(evidence_id, requirement.requirement_id, Stance.SUPPORTS, "code",
                                           "result of a correctly executed plan with the goal's conditions")
        if state == CheckState.COMPLETED and check.substitutes_check_id and self._covers(check, performed):
            original = self.ledger.checks[check.substitutes_check_id]
            if original.state != CheckState.SUBSTITUTED:
                self.ledger.update_check(original.check_id, state=CheckState.SUBSTITUTED)
        if state == CheckState.COMPLETED and check.check_type in EXHAUSTIVE_CHECK_TYPES \
                and requirement.strictness == "strict" and not self._chain_evidence(check_id):
            self._record_empty_check(check_id)
        reason = _correctable(check, result)
        if reason and (self._reopened or self._corrections < MAX_INPUT_CORRECTIONS):
            # The model can correct this plan (a contract error, or an empty result whose text condition names no
            # value of its column): the check opens again and the next assist round gets the reason. The result
            # stays in the ledger as unconfirmed evidence (its warning or error keeps it out of the answer).
            self.ledger.update_check(check_id, state=CheckState.PENDING, parameters=self.ledger.checks[
                check_id].parameters.model_copy(update={"tool_input": None}))
            # every check reopened before the next assist call is corrected in that one round
            self._assist_rejected = [*self._assist_rejected,
                                     {"check_id": check_id, "tool": result.tool.value, "reason": reason}]
            if not self._reopened:
                self._corrections += 1
                self._reopened = True
            # `reason` goes to the model; the log says which error or warning, not its text
            log_event(LOG, "check reopened for correction", run_id=self.run.run_id, check_id=check_id,
                      error_code=result.error.code if result.error else None,
                      warnings=[name for name in (result.output or {}).get("warnings") or ()
                                if name in _CORRECTABLE_WARNINGS])

    def _confirmed_result(self, check_id: CheckId, state: CheckState, outcome: ToolOutcome, tool_input: dict) -> bool:
        """Whether code alone may judge a `calculate` result as supporting its requirement (structure 7.8, plan
        A-05/A-08): the call succeeded over its whole target, the operation is the goal's planned calculation and
        every operand taken from the ledger is valid evidence already judged `supports`. A `query` result is
        never judged by code: whether its SQL states the question's conditions is the model's judgment (design
        table-datasets §12, R05-1), which receives the SQL and its interpretation with the result."""
        if state != CheckState.COMPLETED or outcome != ToolOutcome.OK:
            return False
        check = self.ledger.checks[check_id]
        if check.check_type != CheckType.CALCULATION:
            return False
        operands = self._evidence_in_input(check)
        return tool_input.get("operation") in (check.parameters.conditions or ()) and operands <= self.valid \
            and all(self._supporting(evidence_id) for evidence_id in operands)

    def _chain_evidence(self, check_id: CheckId) -> bool:
        return any(self._evidence_of_call(call_id) for call_id in self.ledger.checks[check_id].tool_call_ids)

    def _record_empty_check(self, check_id: CheckId) -> None:
        """7.4: a whole-range check completed by code with no match is evidence of the verified empty set
        (`check_result`), judged by code."""
        check = self.ledger.checks[check_id]
        performed = check.performed
        documents = sorted({item.document_id for item in performed.completed_ranges if hasattr(item, "document_id")})
        ref = make_evidence(
            kind="check_result", document_ids=documents, run_id=self.run.run_id,
            check_result={"check_id": check_id, "method": check.check_type.value, "conditions": performed.conditions,
                          "checked_ranges": [item.to_contract() for item in performed.completed_ranges],
                          "exhaustive": True, "tool_call_ids": list(check.tool_call_ids)},
            snapshot_id=self.run.snapshot_id, source_locations=[],
            excerpt=f"{check.check_type.value}: no match in {len(documents)} document(s)",
            provenance=Provenance(origin="source", confidence=None), quality_status="accepted")
        evidence, _ = self.ledger.add_evidence(ref, None)
        self.ledger.assess(evidence.evidence_id, check.requirement_id, Stance.SUPPORTS, "code",
                           "verified empty result of a whole-range check")

    def _progress_signature(self) -> tuple:
        """8.5 진전: new evidence, judgments (candidate narrowing), completed checks, wider checked ranges,
        fewer unmet requirements."""
        return (len(self.ledger.evidence),
                sum(len(item.assessments) for item in self.ledger.evidence.values()),
                sum(1 for check in self.ledger.checks.values() if check.state in DONE),
                sum(len(check.performed.completed_ranges) for check in self.ledger.checks.values() if check.performed),
                sum(1 for item in self.ledger.requirements.values() if item.status == RequirementStatus.SATISFIED),
                sum(1 for check in self.ledger.checks.values() if check.parameters.tool_input))

    # --- answer -----------------------------------------------------------------------------------------

    def _answer(self) -> str:
        if self.status == RunStatus.RUNNING:
            self._set_status(RunStatus.ANSWERING)
        self.settled = True
        self._reprovide()
        self._judge_state()  # 8.5 (1)-(3): access again, invalidate, re-judge before assembly
        self._checkpoint()
        self.answer_attempts += 1
        answer = self._assemble()
        if answer is None:
            return "fail"
        missing = self._missing_required_claims(answer)
        stop = self.stop_reason or StopReason.GOALS_RESOLVED
        if missing and self.answer_attempts < self.deps.settings.max_answer_attempts and stop not in (
                StopReason.LIMIT_EXHAUSTED,) and self.budget.remaining("max_model_calls") > 1:
            for goal_id in missing:  # 9.2: reopen the goal and resume the search (answering → running)
                self.ledger.record_change(goal_id, "reopened", "a required claim was removed by verification",
                                          [goal_id])
            self.reopened = set(missing)
            self.stop_reason = None
            self.settled = False
            self.no_progress = 0
            self._set_status(RunStatus.RUNNING)
            self._judge_state()
            self._checkpoint()
            return "select"
        self.answer = answer
        return "finalize"

    def _judge_claims(self, draft) -> None:
        """Structure 7.8 entailment of the claims code could not settle and that carry a required goal: one
        `answer_generation` call per answer pass for all of them (its usage in `Run.model_usages`), within the run
        limits (`_model_call`; refused → they stay unverifiable). A claim judged before in this run (same
        expression and cited evidence) takes that judgment without a new call. The judgment is recorded on the
        claim's goal (`judged by model`)."""
        pending = []
        for item in assembly.key_claims(draft, self.ledger):
            key = assembly.claim_key(item)
            if key in self.claim_judgments:
                self._take_judgment(item, self.claim_judgments[key])
            else:
                pending.append((key, item))
        if not pending:
            return
        claims = [item for _, item in pending]
        documents = sorted({doc for item in claims for evidence_id in item.evidence_ids
                            for doc in self.ledger.evidence[evidence_id].evidence_ref.document_ids})
        try:
            reply = self._model_call(False, TaskType.ANSWER_GENERATION, documents, assembly.ENTAIL,
                                     assembly.entailment_input(self.ledger, claims, self._content_of))
        except AgentModelError:
            reply = None
        if reply is None:
            return
        self.model_usages.append(reply.usage)
        verdicts = assembly.parse_entailment(reply.value, len(pending))
        for index, (key, item) in enumerate(pending, 1):
            if index in verdicts:
                self.claim_judgments[key] = verdicts[index]
                self._take_judgment(item, verdicts[index])
                self.ledger.record_change(item.goal_id, "claim judged",
                                          f"judged by model: {verdicts[index].value}", [item.goal_id])

    @staticmethod
    def _take_judgment(item, support: ClaimSupport) -> None:
        item.support, item.judged_by, item.needs_judgment = support, "model", False
        item.reason = f"entailment judged by the model: {support.value}"

    def _missing_required_claims(self, answer: Answer) -> list[GoalId]:
        supported = {claim.goal_id for claim in answer.claims if claim.support == ClaimSupport.SUPPORTED}
        return [goal.goal_id for goal in self.ledger.required_goals()
                if goal.parent_goal_id is None and goal.verdict == GoalVerdict.SATISFIED
                and goal.goal_id not in supported]

    def _titles(self, evidence_ids) -> dict[str, str | None]:
        titles = {}
        for evidence_id in evidence_ids:
            for document_id in self.ledger.evidence[evidence_id].evidence_ref.document_ids:
                if document_id not in titles:
                    record = self.deps.documents.get_document(document_id)
                    titles[document_id] = record.document.file.file_name if record else None
        return titles

    def _assemble(self) -> Answer | None:
        settings = self.deps.settings
        evidence_ids = assembly.answer_evidence(self.ledger, self.valid)
        body, claims, numbered = "", [], []
        if evidence_ids:
            payload, mapping, partial = assembly.prompt_input(
                self.ledger, self.request.question, evidence_ids, settings.answer_budget_bytes,
                self.request.answer_options.output_format, self._content_of)
            self.incomplete = assembly.incomplete_goals(self.ledger, partial)
            documents = sorted({doc for evidence_id in mapping.values()
                                for doc in self.ledger.evidence[evidence_id].evidence_ref.document_ids})
            try:
                reply = self._model_call(False, TaskType.ANSWER_GENERATION, documents, assembly.SYSTEM, payload)
            except AgentModelError:
                reply = None
            if reply is not None:
                self.model_usages.append(reply.usage)
                draft = assembly.verify_text(reply.value, mapping, self.ledger, self.valid, self._content_of)
                self._judge_claims(draft)
                revise = assembly.revision_input(draft)
                if revise:
                    try:
                        second = self._model_call(False, TaskType.ANSWER_GENERATION, documents, assembly.REVISE,
                                                  {**payload, "previous_answer": reply.value, "unverified": revise})
                    except AgentModelError:
                        second = None
                    if second is not None:
                        self.model_usages.append(second.usage)
                        draft = assembly.verify_text(second.value, mapping, self.ledger, self.valid, self._content_of)
                        self._judge_claims(draft)
                kept = Counter(item.support.value for item in draft.verified)
                log_event(LOG, "answer draft verified", run_id=self.run.run_id, characters=len(reply.value or ""),
                          statements=len(draft.verified), verification=dict(kept))
                body, claims, numbered = assembly.build_body(draft)
            else:
                log_event(LOG, "no answer model reply (limit reached or call failed)", logging.WARNING,
                          run_id=self.run.run_id)
        clarifications = assembly.clarifications(self.ledger, self.valid, self._goal_evidence)
        status = decide(self.ledger, claims, incomplete=self.incomplete)
        log_event(LOG, "answer decided", run_id=self.run.run_id, status=status.value, evidence=len(evidence_ids),
                  claims=len(claims),
                  supported=sum(1 for claim in claims if claim.support == ClaimSupport.SUPPORTED),
                  clarifications=len(clarifications))
        if not claims:
            body = assembly.status_body(status, clarifications)
        elif clarifications:
            # A line of its own between: the questions are not more items of a list the answer ends with.
            body = markdown.normalize(body + "\n\n추가로 확인이 필요합니다.\n\n"
                                      + "\n".join(f"- {item.question}" for item in clarifications))
        citations = assembly.citations_of(numbered, self.ledger, self._titles([item for _, item in numbered]))
        return Answer(run_id=self.run.run_id, answer_status=status, body=body, citations=citations, claims=claims,
                      **({"steps": steps} if (steps := assembly.steps_of(self.ledger, claims)) else {}),
                      goals=assembly.goal_outcomes(self.ledger), coverage=assembly.coverage_reports(self.ledger),
                      clarifications=clarifications, stop_reason=self.stop_reason or StopReason.GOALS_RESOLVED,
                      snapshot_id=self.run.snapshot_id, completed_at=self.deps.clock())

    def _allowed(self):
        facts = Facts(self.deps.documents)
        return lambda documents: accessible(self.context, facts, documents)

    def _evidence_ref(self, evidence_id):
        item = self.ledger.evidence.get(evidence_id)
        return item.evidence_ref if item else None

    def _confirmed_output(self, answer: Answer, *, supported_only: bool = False) -> Answer | None:
        """8.5: the same access judgment right before the output; dependent content leaves and the status is
        decided again on what remains."""
        drop = {claim.claim_id for claim in answer.claims
                if supported_only and claim.support != ClaimSupport.SUPPORTED}
        checked = redact(answer, self._allowed(), evidence_lookup=self._evidence_ref, drop=drop)
        if checked is None:
            return None
        if checked is answer:
            return answer
        status = decide(self.ledger, checked.claims, incomplete=self.incomplete)
        update = {**checked.to_contract(), "answer_status": status.value}
        if not checked.claims:
            update["body"] = assembly.status_body(status, checked.clarifications)
        return Answer.model_validate(update)

    def _finalize(self) -> str:
        answer = self.answer
        output = self._confirmed_output(answer)
        if output is None:  # nothing separable remains: the status on no claims, with no derived detail
            status = decide(self.ledger, [])
            data = {**answer.to_contract(), "answer_status": status.value, "claims": [], "citations": [],
                    "body": assembly.status_body(status, []), "clarifications": [], "coverage": [], "goals": []}
            data.pop("steps", None)
            output = Answer.model_validate(data)
        self._checkpoint()
        try:
            finished = self.deps.runs.finish_run(self.run.run_id, RunStatus.COMPLETED, output.stop_reason,
                                                 output.to_contract(), self.ledger.state_version, self.token)
        except StoreError as error:
            if error.code == "RUN_CANCEL_REQUESTED":
                return "cancel"
            raise
        self._after_finish(finished, output)
        return "end"

    def finish_cancelled(self) -> None:
        """End the run by the cancel rule now (a cancel request found no runtime holding the run)."""
        self._cancel()

    def _cancel(self) -> str:
        """8.5 검색 중단: no new work; with `allow_partial` and supported claims already verified, an answer from
        them only (no model call), after the same access judgment; otherwise no answer."""
        output = None
        if self.request.answer_options.allow_partial and self.answer is not None and any(
                claim.support == ClaimSupport.SUPPORTED for claim in self.answer.claims):
            partial = Answer.model_validate({**self.answer.to_contract(), "stop_reason": StopReason.CANCELLED.value})
            output = self._confirmed_output(partial, supported_only=True)
            if output is not None and not any(claim.support == ClaimSupport.SUPPORTED for claim in output.claims):
                output = None
        try:
            self._checkpoint()
            finished = self.deps.runs.finish_run(self.run.run_id, RunStatus.CANCELLED, StopReason.CANCELLED,
                                                 output.to_contract() if output else None, self.ledger.state_version,
                                                 self.token)
        except StoreError as error:
            if error.code in ("STALE_WORKER", "RUN_ALREADY_FINISHED"):
                raise LostRun() from error
            raise
        self._after_finish(finished, output)
        return "end"

    def _fail(self) -> str:
        try:
            self._checkpoint()
        except StoreError as error:
            if error.code in ("STALE_WORKER", "RUN_ALREADY_FINISHED"):
                raise LostRun() from error
        try:
            finished = self.deps.runs.finish_run(self.run.run_id, RunStatus.FAILED, StopReason.INTERNAL_ERROR, None,
                                                 self.ledger.state_version, self.token)
        except StoreError as error:
            if error.code == "RUN_CANCEL_REQUESTED":
                finished = self.deps.runs.finish_run(self.run.run_id, RunStatus.CANCELLED, StopReason.CANCELLED,
                                                     None, self.ledger.state_version, self.token)
            elif error.code in ("STALE_WORKER", "RUN_ALREADY_FINISHED"):
                raise LostRun() from error
            else:
                raise
        self._after_finish(finished, None)
        return "end"

    def _after_finish(self, run: Run, answer: Answer | None) -> None:
        complete_after_finish(self.deps.runs, self.deps.conversations, run)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _documents_named(value: Any) -> set[DocumentId]:
    """Documents a tool input names directly (element references, ranges, filters)."""
    found: set[DocumentId] = set()
    if isinstance(value, dict):
        if isinstance(value.get("document_id"), str):
            found.add(value["document_id"])
        if isinstance(value.get("document_ids"), list):
            found |= {item for item in value["document_ids"] if isinstance(item, str)}
        for item in value.values():
            found |= _documents_named(item)
    elif isinstance(value, list):
        for item in value:
            found |= _documents_named(item)
    return found


def complete_after_finish(runs, conversations, run: Run) -> None:
    """8.6: the final events and the conversation turn of a finished run, from its stored result only
    (idempotent; also the run-worker's recovery)."""
    from indexer.store.runs.interface import build_turn

    stored = runs.get_answer(run.run_id)
    ledger = runs.get_ledger(run.run_id)
    version = (ledger or {}).get("state_version", 0)
    runs.append_event(run.run_id, "run.status", {"status": run.status.value, "state_version": version})
    if stored is not None:
        runs.append_event(run.run_id, "answer.completed", stored)
    if run.request.conversation_id:
        conversations.append_turn(run.request.conversation_id, build_turn(run, stored, ledger))

