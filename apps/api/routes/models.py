"""Model settings (contract 1.10, 10.2; plan X-06): providers, registered models, task defaults and the model
options a user may pick.

Settings endpoints use the settings access check of 10.1 (`require_settings`); writes also take the request
context. `credential` is write-only: it goes to the secret store and only `credential_ref` is kept; it is never
returned, logged or put into an error. Omitting it keeps the current credential.
"""
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Response
from indexer.contract.common import Permission
from indexer.contract.documents import PageOcr
from indexer.contract.model_refs import TaskType
from indexer.contract.model_registry import (
    TASK_MODEL_REQUIREMENTS,
    ModelCapability,
    ModelProvider,
    ModelType,
    RegisteredModel,
    supports_fallback,
)
from indexer.model_gateway.adapters import SPECS
from indexer.model_gateway.decision import QUESTION_TASKS, UPLOAD_TASKS
from indexer.model_registry import ModelRegistryService, model_error
from indexer.model_registry.catalog import ValidationOutcome
from indexer.model_registry.service import effective_availability
from pydantic import BaseModel, ConfigDict, Field

from apps.api.deps import Body, ServicesDep, require_permission, settings_access, signed_in
from apps.api.request_context import RequestContextDep

router = APIRouter()
settings_only = [Depends(settings_access)]
Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")]


class ProviderFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_kind: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=1, max_length=1000)
    credential_ref: str | None = Field(default=None, max_length=300)
    data_location: Literal["external", "local"]
    enabled: bool = True


class ProviderBody(Body):
    provider: ProviderFields
    credential: str | None = Field(default=None, min_length=1, max_length=8192)


class ModelFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_id: Identifier
    model_type: ModelType
    provider_model_name: str = Field(min_length=1, max_length=300)
    display_name: str = Field(min_length=1, max_length=200)
    settings: dict[str, str | int | float | bool] = Field(default_factory=dict)
    capabilities: list[ModelCapability] = Field(default_factory=list)
    enabled: bool = True


class ModelBody(Body):
    model: ModelFields


class EnabledBody(Body):
    enabled: bool


class TaskDefaultFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_type: TaskType
    model_id: Identifier
    fallback_model_ids: list[Identifier] = Field(default_factory=list, max_length=10)
    page_ocr: PageOcr | None = None  # `layout_analysis` only (contract 2.4): the operator default of the page reading
    expected_updated_at: datetime | None = None


class TaskDefaultsBody(Body):
    defaults: list[TaskDefaultFields] = Field(max_length=len(TaskType))


def registry(s) -> ModelRegistryService:
    if s.models is None:
        raise model_error("DEPENDENCY_UNAVAILABLE", "모델 등록 저장소를 사용할 수 없습니다.")
    return s.models


def _outcome(outcome: ValidationOutcome) -> dict[str, Any]:
    return {"ok": outcome.ok, "error": outcome.error.to_contract() if outcome.error else None,
            "capabilities": sorted(item.value for item in outcome.capabilities) if outcome.capabilities else None}


# Presentation metadata: the currently wired model call paths, not every reserved contract task.
# The page reading (layout_analysis, a document parser) and the image OCR (ocr, an OCR model) are two tasks; query
# rewrite is part of goal analysis.
ACTIVE_TASKS = frozenset({
    TaskType.LAYOUT_ANALYSIS, TaskType.OCR, TaskType.EMBEDDING, TaskType.RERANKING,
    TaskType.AGENT_REASONING, TaskType.ANSWER_GENERATION, TaskType.SECURITY_ASSESSMENT,
    TaskType.DOCUMENT_SUMMARIZATION, TaskType.IMAGE_REVIEW, TaskType.TEXT_REVIEW,
})


def _configuration(service: ModelRegistryService) -> tuple[list, list[RegisteredModel], list]:
    """Connections, models (availability as their connection makes it) and task defaults of one snapshot."""
    providers, models, defaults = service.store.read_configuration()
    by_id = {item.provider_id: item for item in providers}
    result = []
    for model in models:
        provider = by_id.get(model.provider_id)
        spec = service.catalog.spec(provider.provider_kind) if provider else None
        result.append(model.model_copy(update={"availability": effective_availability(model, provider, spec)}))
    return providers, result, defaults


@router.get("/v1/model-configuration", dependencies=settings_only)
def model_configuration(s: ServicesDep):
    """Read the runtime adapter declarations and task requirements in one request (issue #45)."""
    service = registry(s)
    adapters = []
    for kind in sorted(SPECS):
        spec = service.catalog.spec(kind)
        if spec is None:
            continue
        adapters.append({
            "provider_kind": kind, "requires_credential": spec.requires_credential,
            "validation_kind": "connection" if kind == "openai_compatible" else "configuration",
            "model_types": [{
                "model_type": model_type.value,
                "capabilities": sorted(cap.value for cap in spec.capabilities[model_type]),
                "settings": [{
                    "key": key, "types": [value.__name__ for value in setting.types],
                    "required": setting.required,
                } for key, setting in spec.settings.get(model_type, {}).items()],
                # what a document parser can be asked of its page OCR (contract 2.4): forced OCR, a dpi range
                **({"page_ocr": {"forced_ocr": spec.page_ocr[model_type].forced_ocr,
                                 "dpi_range": list(spec.page_ocr[model_type].dpi_range)
                                 if spec.page_ocr[model_type].dpi_range else None}}
                   if model_type in spec.page_ocr else {}),
            } for model_type in sorted(spec.model_types)],
        })
    providers, configured, defaults = _configuration(service)
    models = [model.to_contract() for model in configured]
    return {
        "adapters": adapters,
        "tasks": [{
            "task_type": task.value, "active": task in ACTIVE_TASKS,
            "model_types": sorted(item.value for item in types),
            "capabilities": sorted(item.value for item in caps),
            "fallback_supported": supports_fallback(task),
        } for task, (types, caps) in TASK_MODEL_REQUIREMENTS.items()],
        "providers": [item.to_contract() for item in providers],
        "models": models,
        "defaults": [item.to_contract() for item in defaults],
    }


# --- providers -----------------------------------------------------------------------------------------------


@router.get("/v1/model-providers", dependencies=settings_only)
def list_providers(s: ServicesDep):
    return {"providers": [item.to_contract() for item in registry(s).providers()]}


@router.get("/v1/model-providers/{provider_id}", dependencies=settings_only)
def get_provider(s: ServicesDep, provider_id: Identifier):
    return registry(s).provider(provider_id).to_contract()


@router.put("/v1/model-providers/{provider_id}", dependencies=settings_only)
def put_provider(context: RequestContextDep, s: ServicesDep, provider_id: Identifier, body: ProviderBody,
                 create_only: bool = False, expected_updated_at: datetime | None = None):
    provider = ModelProvider(provider_id=provider_id, **body.provider.model_dump(), connection_version=1,
                             updated_at=datetime.now(UTC))
    return registry(s).put_provider(provider, body.credential, create_only=create_only,
                                    expected_updated_at=expected_updated_at).to_contract()


@router.put("/v1/model-providers/{provider_id}/enabled", dependencies=settings_only)
def set_provider_enabled(context: RequestContextDep, s: ServicesDep, provider_id: Identifier, body: EnabledBody):
    return registry(s).set_provider_enabled(provider_id, body.enabled).to_contract()


@router.delete("/v1/model-providers/{provider_id}", status_code=204, dependencies=settings_only)
def delete_provider(context: RequestContextDep, s: ServicesDep, provider_id: Identifier):
    registry(s).delete_provider(provider_id)
    return Response(status_code=204)


@router.post("/v1/model-providers/{provider_id}/validate", dependencies=settings_only)
def validate_provider(context: RequestContextDep, s: ServicesDep, provider_id: Identifier, body: Body):
    service = registry(s)
    outcome = service.validate_provider(provider_id)
    return {"provider": service.provider(provider_id).to_contract(), "validation": _outcome(outcome)}


# --- models --------------------------------------------------------------------------------------------------


@router.get("/v1/models", dependencies=settings_only)
def list_models(s: ServicesDep, model_type: ModelType | None = None, task_type: TaskType | None = None):
    return {"models": [item.to_contract() for item in registry(s).store.list_models(model_type, task_type)]}


@router.get("/v1/models/{model_id}", dependencies=settings_only)
def get_model(s: ServicesDep, model_id: Identifier):
    return registry(s).get_model(model_id).to_contract()


@router.put("/v1/models/{model_id}", dependencies=settings_only)
def put_model(context: RequestContextDep, s: ServicesDep, model_id: Identifier, body: ModelBody,
              create_only: bool = False, expected_model_version: int | None = None,
              expected_enabled: bool | None = None):
    """`model_version`, `settings_hash` and `availability` are computed by the registry."""
    fields = body.model.model_dump()
    model = RegisteredModel(model_id=model_id, model_version=1, availability={"state": "ready", "checked_at": None},
                            settings_hash="pending", **fields)
    return registry(s).put_model(model, create_only=create_only, expected_model_version=expected_model_version,
                                 expected_enabled=expected_enabled).to_contract()


@router.put("/v1/models/{model_id}/enabled", dependencies=settings_only)
def set_model_enabled(context: RequestContextDep, s: ServicesDep, model_id: Identifier, body: EnabledBody):
    return registry(s).set_model_enabled(model_id, body.enabled).to_contract()


@router.delete("/v1/models/{model_id}", status_code=204, dependencies=settings_only)
def delete_model(context: RequestContextDep, s: ServicesDep, model_id: Identifier):
    registry(s).delete_model(model_id)
    return Response(status_code=204)


@router.post("/v1/models/{model_id}/validate", dependencies=settings_only)
def validate_model(context: RequestContextDep, s: ServicesDep, model_id: Identifier, body: Body):
    service = registry(s)
    outcome = service.validate_model(model_id)
    return {"model": service.get_model(model_id).to_contract(), "validation": _outcome(outcome)}


# --- task defaults -------------------------------------------------------------------------------------------


@router.get("/v1/task-model-defaults", dependencies=settings_only)
def get_task_defaults(s: ServicesDep):
    return [item.to_contract() for item in registry(s).store.get_task_defaults()]


@router.put("/v1/task-model-defaults", dependencies=settings_only)
def put_task_defaults(context: RequestContextDep, s: ServicesDep, body: TaskDefaultsBody):
    """Each listed task type gets its default and fallbacks (compare-and-set on the stored `updated_at`); task
    types not listed keep theirs. All or nothing: one invalid item stores none. Returns every stored default."""
    service = registry(s)
    stored = {item.task_type: item for item in service.store.get_task_defaults()}
    # a default saved without `page_ocr` keeps the one stored (clearing it is saying `null`): a client that only changes
    # the model never wipes the operator's reading defaults
    service.put_task_defaults([(item.task_type, item.model_id, item.fallback_model_ids,
                                item.page_ocr if "page_ocr" in item.model_fields_set
                                else stored[item.task_type].page_ocr if item.task_type in stored else None)
                               for item in body.defaults],
                              context.actor, expected={item.task_type: item.expected_updated_at
                                                       for item in body.defaults
                                                       if "expected_updated_at" in item.model_fields_set})
    return [item.to_contract() for item in service.store.get_task_defaults()]


@router.delete("/v1/task-model-defaults/{task_type}", status_code=204, dependencies=settings_only)
def clear_task_default(context: RequestContextDep, s: ServicesDep, task_type: TaskType,
                       expected_updated_at: datetime):
    registry(s).clear_task_default(task_type, expected_updated_at)
    return Response(status_code=204)


# --- options for users (10.2 model-options) ------------------------------------------------------------------

USER_TASKS = UPLOAD_TASKS | QUESTION_TASKS


@router.get("/v1/model-options/catalog", dependencies=[Depends(signed_in)])
def model_options_catalog(context: RequestContextDep, s: ServicesDep, purpose: Literal["upload", "question"]):
    """Only tasks with a currently wired execution path; the existing per-task API stays compatible."""
    require_permission(context, Permission.DOCUMENT_UPLOAD if purpose == "upload" else Permission.DOCUMENT_SEARCH)
    tasks = sorted((UPLOAD_TASKS if purpose == "upload" else QUESTION_TASKS) & ACTIVE_TASKS)
    if s.models is None:
        return {task.value: {"models": [], "default_model_id": None} for task in tasks}
    _, models, stored = _configuration(s.models)
    defaults = {item.task_type: item for item in stored}
    result = {}
    for task in tasks:
        types, caps = TASK_MODEL_REQUIREMENTS[task]
        options = [model for model in models if model.availability.state == "ready"
                   and model.model_type in types and caps <= set(model.capabilities)]
        default = defaults.get(task)
        result[task.value] = _options_view(options, default.model_id if default else None)
    return result


@router.get("/v1/model-options", dependencies=[Depends(signed_in)])
def model_options(context: RequestContextDep, s: ServicesDep, task_type: TaskType):
    """Models a user may pick for an upload/reprocess or question task type (1.10 ModelSelection table):
    enabled, ready, of the right type and capabilities. Other task types are `INVALID_REQUEST`."""
    require_permission(context, Permission.DOCUMENT_UPLOAD, Permission.DOCUMENT_SEARCH)
    if task_type not in USER_TASKS:
        raise model_error("INVALID_REQUEST", "이 작업 유형은 사용자가 모델을 고르지 않습니다.")
    if s.models is None:
        return {"models": [], "default_model_id": None}
    options = s.models.options(task_type)
    default = s.models.task_default(task_type)
    return _options_view(options, default.model_id if default else None)


def _options_view(options: list[RegisteredModel], default_id: str | None) -> dict:
    ids = {item.model_id for item in options}
    return {"models": [{"model_id": item.model_id, "display_name": item.display_name,
                        "model_type": item.model_type.value,
                        "capabilities": [capability.value for capability in item.capabilities]} for item in options],
            "default_model_id": default_id if default_id in ids else None}
