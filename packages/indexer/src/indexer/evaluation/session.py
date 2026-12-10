"""The evaluation's read snapshot and its `search` calls through the tool executor.

One session is one run of the evaluation's requester (`RequestContext`, given by the operator as for any request):
the run fixes the read snapshot (4.4) — the documents the requester can read when it starts, each at its
visible generation — and every search of every variant and case is a `search` tool call of that run, so what is
scored is what the requester would be given: access, the pre-provision check and the generated representations'
rules are the executor's (6.9), not re-implemented here.

The run lives in a run store of its own (memory): an evaluation leaves no run, question or tool result in the
operator's database, and its snapshot expires (`SNAPSHOT_TTL`) so it does not keep superseded publications.
"""
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from indexer.agent.service import AgentError, AgentService
from indexer.contract.common import RequestContext
from indexer.contract.model_refs import TaskType
from indexer.contract.tools import ToolCall, ToolOutcome
from indexer.tools import RunScope
from indexer.tools.common import Facts, accessible

SNAPSHOT_TTL = timedelta(hours=24)
LEASE_TTL = timedelta(hours=12)  # the run is this session's alone: a call is never refused for a lapsed lease
# failures of one call that say nothing about the evaluation as a whole (a slow dependency, a deadline): the case is
# `failed` (`runner.execution`) and the evaluation goes on; any other failure is a mistake of the setup and stops it
CASE_FAILURES = frozenset({"DEADLINE_EXCEEDED", "DEPENDENCY_UNAVAILABLE"})
QUESTION = "retrieval quality evaluation"  # the run's question: no content, nothing is answered


class EvaluationError(RuntimeError):
    """The evaluation cannot give numbers that mean what they say (a failed call, a changed snapshot, a variant
    that did not run what it names)."""


class Unreadable(EvaluationError):
    """A part of the source the store cannot return even in its smallest piece (one cell over its result size or
    cell length limits): the evidence cannot be judged. Not a miss of the search, and not the end of the evaluation:
    the case records it (`runner`)."""


@dataclass
class ModelUseLog:
    """The models the gateway really called (`ModelGateway.usage_sink`): what a result's embedding and
    reranking models and their versions are, not what was configured."""
    entries: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, usage, call) -> None:
        self.entries.append({"task_type": TaskType(call.task_type).value, "model_id": usage.model.model_id,
                             "model_version": usage.model.model_version, "provider_id": usage.provider_id,
                             "provider_model_name": usage.provider_model_name,
                             "connection_version": usage.connection_version, "selected_by": usage.selected_by})

    def take(self) -> list[dict[str, Any]]:
        """The distinct models used since the last `take`, with how many calls each had."""
        counts: dict[str, dict[str, Any]] = {}
        for entry in self.entries:
            key = repr(sorted(entry.items()))
            counts.setdefault(key, {**entry, "calls": 0})["calls"] += 1
        self.entries = []
        return sorted(counts.values(), key=lambda entry: (entry["task_type"], entry["model_id"],
                                                          entry["model_version"]))


@dataclass(frozen=True)
class SearchCall:
    """The result of one `search` tool call, as saved: `hits` are the provided ones only."""
    outcome: str
    hits: list[dict[str, Any]]
    counts: Mapping[str, Any]
    channels_used: list[dict[str, Any]]
    elapsed_ms: float
    rerank_failed: bool = False


class EvaluationSession:
    def __init__(self, agent: AgentService, context: RequestContext, *,
                 embedding_model_ids: Sequence[str] = (), deadline_ms: int = 120_000,
                 clock: Callable[[], float] = time.perf_counter):
        self.agent, self.context, self.deadline_ms, self.clock = agent, context, deadline_ms, clock
        self.embedding_model_ids = list(embedding_model_ids)
        options = {"model_selection": {TaskType.EMBEDDING.value: self.embedding_model_ids}} \
            if self.embedding_model_ids else None
        try:
            self.run = agent.create_run(context, QUESTION, model_options=options,
                                        snapshot_expires_at=agent.deps.clock() + SNAPSHOT_TTL)
        except AgentError as error:
            raise EvaluationError(f"the read snapshot could not be taken: {error.error.code}") from error
        self.token = agent.runs.acquire_lease(self.run.run_id, "evaluation", LEASE_TTL).fencing_token
        self.snapshot = agent.deps.publication.get_snapshot(self.run.snapshot_id)
        self.generations = self._pinned()
        self.readable = self._readable()
        self.calls = 0

    def _pinned(self) -> dict[str, int | None]:
        """Each document of the snapshot and the generation it shows."""
        return {item.visibility.document_id: item.visibility.visible_generation
                for item in self.agent.deps.publication.snapshot_documents(self.run.snapshot_id)}

    def _readable(self) -> frozenset[str]:
        """The documents of the snapshot the requester can read now: every search judges access again with
        current values (4.9), so these — not only the snapshot's documents — are what a search ranges over."""
        facts = Facts(self.agent.deps.documents)
        return frozenset(document_id for document_id in self.generations
                         if accessible(self.context, facts, [document_id]))

    def check_snapshot(self) -> None:
        """What is evaluated is what it was when the session began: the snapshot's documents and generations, and
        the documents of it the requester can read (a deletion, an approval or a scope change during the run would
        make the numbers of one run those of two states). The access is not pinned, only watched."""
        if self._pinned() != self.generations:
            raise EvaluationError("the read snapshot changed during the evaluation")
        if self._readable() != self.readable:
            raise EvaluationError("the requester's access to the snapshot's documents changed during the evaluation")

    def search(self, query: str, limit: int, *, channels: Sequence[str], rerank: bool) -> SearchCall:
        self.calls += 1
        data: dict[str, Any] = {"mode": "ranked", "query": query, "limit": limit, "channels": list(channels),
                                "rerank": rerank}
        if self.embedding_model_ids:
            data["embedding_model_ids"] = self.embedding_model_ids
        call = ToolCall.model_validate({
            "tool_call_id": f"E{self.calls}", "run_id": self.run.run_id, "tool": "search",
            "snapshot_id": self.run.snapshot_id, "request_context": self.context.to_contract(), "input": data,
            "deadline_ms": self.deadline_ms})
        scope = RunScope(run_id=self.run.run_id, snapshot_id=self.run.snapshot_id, request_context=self.context,
                         question=QUESTION)
        started = self.clock()
        executed = self.agent.deps.executor.execute(call, scope, self.token)
        elapsed = (self.clock() - started) * 1000
        result = executed.result
        if result.outcome in (ToolOutcome.ERROR, ToolOutcome.UNSUPPORTED):
            if result.error.retryable or result.error.code in CASE_FAILURES:  # this case's search failed: a failed case
                return SearchCall(result.outcome.value, [], {}, [], elapsed)
            raise EvaluationError(f"the search call failed: {result.error.code}")
        output = result.output or {}
        hits = output["hits"]["items"]
        for hit in hits:  # a result of another state of the documents cannot be scored with this snapshot's
            ref = hit["element_ref"]
            if self.generations.get(ref["document_id"]) != ref["generation"]:
                raise EvaluationError("a hit lies outside the read snapshot's generations")
        return SearchCall(result.outcome.value, hits, output["counts"], output["channels_used"], elapsed,
                          "rerank_error" in output)
