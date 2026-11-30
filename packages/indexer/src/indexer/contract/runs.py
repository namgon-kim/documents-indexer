"""Contract 7.1 run request, 7.8 conversation state, 8.1 run, 8.2 execution limits and 8.5 stop reasons.

Goal, ledger, tool result, answer and conversation turn types (6-7, 9) are not implemented yet; stores keep
them as contract-shaped JSON objects until their sections land.
"""
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field

from indexer.contract.base import ContractModel
from indexer.contract.common import (
    Actor,
    CollectionId,
    ConversationId,
    DocumentId,
    RequestContext,
    RunId,
    SnapshotId,
)
from indexer.contract.ingestion import Lease
from indexer.contract.model_refs import ModelSelection, ModelUsage


class RequestedScope(ContractModel):
    collection_ids: list[CollectionId] | None = None
    document_ids: list[DocumentId] | None = None
    tags: list[str] | None = None
    published_only: bool


class AnswerOptions(ContractModel):
    allow_partial: bool
    output_format: Literal["text", "table", "list"] | None


class ModelOptions(ContractModel):
    model_selection: ModelSelection | None = None
    reasoning_effort: str | None = None


class RunRequest(ContractModel):
    run_id: RunId
    conversation_id: ConversationId | None = None
    question: str = Field(min_length=1, max_length=2000)
    requested_scope: RequestedScope
    answer_options: AnswerOptions
    request_context: RequestContext
    model_options: ModelOptions | None = None
    created_at: datetime


class ExecutionLimits(ContractModel):
    max_logical_depth: int
    max_actions: int
    max_tool_calls: int
    max_model_calls: int
    max_model_tokens: int
    max_wall_time_ms: int
    max_parallel_actions: int
    max_retries_per_action: int


class ExecutionUsage(ContractModel):
    used: ExecutionLimits
    reserved: ExecutionLimits


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    ANSWERING = "answering"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


TERMINAL_RUN_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.CANCELLED, RunStatus.FAILED})


class StopReason(StrEnum):
    GOALS_RESOLVED = "goals_resolved"
    NO_EXECUTABLE_ACTION = "no_executable_action"
    NO_PROGRESS = "no_progress"
    CYCLE_DETECTED = "cycle_detected"
    LIMIT_EXHAUSTED = "limit_exhausted"
    CANCELLED = "cancelled"
    INTERNAL_ERROR = "internal_error"


class RunCancelRequest(ContractModel):
    requested_by: Actor
    requested_at: datetime


class Run(ContractModel):
    run_id: RunId
    request: RunRequest
    snapshot_id: SnapshotId
    status: RunStatus
    stop_reason: StopReason | None
    limits: ExecutionLimits
    usage: ExecutionUsage
    model_usages: list[ModelUsage]
    lease: Lease | None
    cancel_requested: RunCancelRequest | None
    contract_version: str
    started_at: datetime
    finished_at: datetime | None


class ConversationState(ContractModel):
    conversation_id: ConversationId
    owner: Actor
    turns: list[dict[str, Any]]  # ConversationTurn (7.8) as contract-shaped JSON until its section lands
