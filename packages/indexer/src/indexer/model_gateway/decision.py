"""Contract 1.10 model decision rules 1–5 (plan F-06). Pure functions over registry reads.

1. Candidates: request selection → document's stored selection → `TaskModelDefault.model_id` →
   `fallback_model_ids`. An explicit selection (the first two) is the only candidate; fallbacks apply to the
   default only.
2. Each candidate must be enabled, `availability.state = ready`, of the task's model type with its required
   capabilities, and allowed by the combined `DataPolicy` for its connection's `data_location`. A candidate
   whose circuit breaker is open is skipped.
3. An explicit model that fails 2 is never replaced: `MODEL_UNAVAILABLE`, `MODEL_TYPE_MISMATCH` or
   `EXTERNAL_PROCESSING_DISABLED` (`MODEL_NOT_FOUND` when unregistered, `DEPENDENCY_UNAVAILABLE` when its
   breaker is open). For a document's stored selection during processing, the error carries
   `details.deferred = true`: the caller holds the work as in 4 and reprocessing may choose again.
4. When no default candidate passes, the error carries `details.rule = 4` and its code is
   `EXTERNAL_PROCESSING_DISABLED` if the policy blocked any candidate, else `DEPENDENCY_UNAVAILABLE` if a
   breaker was open, else `MODEL_UNAVAILABLE`; `details.causes` lists every candidate's failed condition
   (`MODEL_NOT_FOUND`, `MODEL_UNAVAILABLE`, `MODEL_TYPE_MISMATCH`, …, or `NO_TASK_DEFAULT`). Ingestion defers the region,
   security assessment and Agent map it by their own rules (3.13, 8.7).
5. `embedding` may have several explicit models; each is decided as in 2–3 and none is replaced. Without a
   selection it is the default model alone: a fallback would be a different embedding space.
"""
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from indexer.contract.common import DataPolicy, ModelId
from indexer.contract.model_refs import ModelRef, ModelSelection, ModelUsage, TaskType
from indexer.contract.model_registry import (
    ModelProvider,
    RegisteredModel,
    TaskModelDefault,
    supports_fallback,
)
from indexer.model_registry.catalog import AdapterSpec
from indexer.model_registry.errors import ModelError, model_error
from indexer.model_registry.service import effective_availability, meets_task

SelectedBy = Literal["request", "document", "task_default", "fallback"]
Phase = Literal["request", "processing"]

# Contract 1.10 ModelSelection: task types each request accepts.
UPLOAD_TASKS = frozenset({
    TaskType.LAYOUT_ANALYSIS, TaskType.OCR, TaskType.TABLE_RECOGNITION, TaskType.CHART_RECOGNITION,
    TaskType.DIAGRAM_RECOGNITION, TaskType.FORMULA_RECOGNITION, TaskType.FORM_RECOGNITION,
    TaskType.IMAGE_DESCRIPTION, TaskType.EMBEDDING})
QUESTION_TASKS = frozenset({TaskType.AGENT_REASONING, TaskType.ANSWER_GENERATION, TaskType.QUERY_REWRITE,
                            TaskType.RERANKING, TaskType.EMBEDDING})


def validate_selection(selection: ModelSelection | None, request: Literal["upload", "question"]) -> None:
    """`INVALID_REQUEST` for a task type the request does not accept, or several models for a task other
    than `embedding`."""
    allowed = UPLOAD_TASKS if request == "upload" else QUESTION_TASKS
    for task_type, model_ids in (selection or {}).items():
        if TaskType(task_type) not in allowed:
            raise model_error("INVALID_REQUEST", "the request does not accept a model for this task type",
                              task_type=str(task_type))
        if not model_ids or len(set(model_ids)) != len(model_ids) or (
                TaskType(task_type) != TaskType.EMBEDDING and len(model_ids) != 1):
            raise model_error("INVALID_REQUEST", "a model selection has the wrong number of models",
                              task_type=str(task_type))


@dataclass(frozen=True)
class Decision:
    task_type: TaskType
    model: RegisteredModel
    provider: ModelProvider
    selected_by: SelectedBy
    policy: DataPolicy

    @property
    def breaker_key(self) -> str:
        return f"{self.provider.provider_id}/{self.model.model_id}"

    def usage(self) -> ModelUsage:
        return ModelUsage(model=ModelRef(model_id=self.model.model_id, model_version=self.model.model_version),
                          provider_id=self.provider.provider_id,
                          connection_version=self.provider.connection_version,
                          provider_model_name=self.model.provider_model_name,
                          settings_hash=self.model.settings_hash, selected_by=self.selected_by)


@dataclass(frozen=True)
class RegistryView:
    """Reads the decision needs: a current model with its current provider read together (`get_model_with_
    provider`, one consistent read: never a model of one moment with the connection of another), adapter spec,
    task defaults and the breaker state."""
    get_model_with_provider: Callable[[ModelId], tuple[RegisteredModel | None, ModelProvider | None]]
    spec: Callable[[str], AdapterSpec | None]
    task_default: Callable[[TaskType], TaskModelDefault | None]
    breaker_open: Callable[[str], bool]


def check(task_type: TaskType, model: RegisteredModel | None, provider: ModelProvider | None,
          spec: AdapterSpec | None, policy: DataPolicy, breaker_open: Callable[[str], bool]
          ) -> tuple[str, str] | None:
    """Rule 2 for one candidate; returns (code, message) of the first failed condition, or None."""
    if model is None:
        return "MODEL_NOT_FOUND", "model is not registered"
    if effective_availability(model, provider, spec).state != "ready":
        return "MODEL_UNAVAILABLE", "model is disabled or not ready"
    if not meets_task(model, task_type):
        return "MODEL_TYPE_MISMATCH", "model type or capabilities do not fit the task type"
    if policy.external_transfer == "denied" and provider.data_location == "external":
        return "EXTERNAL_PROCESSING_DISABLED", "the data policy forbids sending this input to an external model"
    if breaker_open(f"{provider.provider_id}/{model.model_id}"):
        return "DEPENDENCY_UNAVAILABLE", "model calls are failing; try again later"
    return None


def _candidates(task_type: TaskType, request_selection: ModelSelection | None,
                document_selection: ModelSelection | None, view: RegistryView
                ) -> tuple[list[tuple[ModelId, SelectedBy]], bool]:
    for selection, selected_by in ((request_selection, "request"), (document_selection, "document")):
        chosen = (selection or {}).get(task_type)
        if chosen:
            return [(model_id, selected_by) for model_id in chosen], True
    default = view.task_default(task_type)
    if default is None:
        return [], False
    fallbacks = default.fallback_model_ids if supports_fallback(task_type) else []
    return [(default.model_id, "task_default"), *((model_id, "fallback") for model_id in fallbacks)], False


def _explicit(task_type: TaskType, model_id: ModelId, selected_by: SelectedBy, phase: Phase,
              policy: DataPolicy, view: RegistryView) -> Decision:
    model, provider = view.get_model_with_provider(model_id)
    spec = view.spec(provider.provider_kind) if provider else None
    failed = check(task_type, model, provider, spec, policy, view.breaker_open)
    if failed:
        details = {"task_type": task_type.value, "selected_by": selected_by, "model_id": model_id, "rule": 3}
        if selected_by == "document" and phase == "processing":
            details["deferred"] = True
        raise model_error(failed[0], failed[1], **details)
    return Decision(task_type, model, provider, selected_by, policy)


def decide_all(task_type: TaskType, *, policy: DataPolicy, view: RegistryView, phase: Phase = "request",
               request_selection: ModelSelection | None = None,
               document_selection: ModelSelection | None = None) -> list[Decision]:
    """All models for the call: one for every task except an explicit multi-model `embedding` (rule 5)."""
    candidates, explicit = _candidates(task_type, request_selection, document_selection, view)
    if explicit:
        if len(candidates) > 1 and task_type != TaskType.EMBEDDING:
            raise model_error("INVALID_REQUEST", "only embedding accepts several models",
                              task_type=task_type.value)
        return [_explicit(task_type, model_id, selected_by, phase, policy, view)
                for model_id, selected_by in candidates]
    if not candidates:
        raise model_error("MODEL_UNAVAILABLE", "no default model is set for the task type",
                          task_type=task_type.value, rule=4, causes="NO_TASK_DEFAULT")
    failures = []
    for model_id, selected_by in candidates:
        model, provider = view.get_model_with_provider(model_id)
        spec = view.spec(provider.provider_kind) if provider else None
        failed = check(task_type, model, provider, spec, policy, view.breaker_open)
        if failed is None:
            return [Decision(task_type, model, provider, selected_by, policy)]
        failures.append(failed[0])
    # A policy block is reported first: 3.13 separates policy limits of a request from real failures.
    if "EXTERNAL_PROCESSING_DISABLED" in failures:
        code, message = "EXTERNAL_PROCESSING_DISABLED", "the data policy forbids every usable configured model"
    elif "DEPENDENCY_UNAVAILABLE" in failures:
        code, message = "DEPENDENCY_UNAVAILABLE", "model calls are failing; try again later"
    else:
        code, message = "MODEL_UNAVAILABLE", "no configured model is available for the task type"
    raise model_error(code, message, task_type=task_type.value, rule=4, causes=",".join(sorted(set(failures))))


def decide(task_type: TaskType, **kwargs) -> Decision:
    decisions = decide_all(task_type, **kwargs)
    if len(decisions) != 1:
        raise model_error("INVALID_REQUEST", "the call needs exactly one model", task_type=task_type.value)
    return decisions[0]


__all__ = ["Decision", "ModelError", "RegistryView", "check", "decide", "decide_all", "validate_selection"]
