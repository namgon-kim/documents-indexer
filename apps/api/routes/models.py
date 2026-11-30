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
from indexer.contract.model_refs import TaskType
from indexer.contract.model_registry import ModelCapability, ModelProvider, ModelType, RegisteredModel
from indexer.model_gateway.decision import QUESTION_TASKS, UPLOAD_TASKS
from indexer.model_registry import ModelRegistryService, model_error
from indexer.model_registry.catalog import ValidationOutcome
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


class TaskDefaultFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_type: TaskType
    model_id: Identifier
    fallback_model_ids: list[Identifier] = Field(default_factory=list, max_length=10)


class TaskDefaultsBody(Body):
    defaults: list[TaskDefaultFields] = Field(max_length=len(TaskType))


def registry(s) -> ModelRegistryService:
    if s.models is None:
        raise model_error("DEPENDENCY_UNAVAILABLE", "모델 등록 저장소를 사용할 수 없습니다.")
    return s.models


def _outcome(outcome: ValidationOutcome) -> dict[str, Any]:
    return {"ok": outcome.ok, "error": outcome.error.to_contract() if outcome.error else None,
            "capabilities": sorted(item.value for item in outcome.capabilities) if outcome.capabilities else None}


# --- providers -----------------------------------------------------------------------------------------------


@router.get("/v1/model-providers", dependencies=settings_only)
def list_providers(s: ServicesDep):
    return {"providers": [item.to_contract() for item in registry(s).providers()]}


@router.get("/v1/model-providers/{provider_id}", dependencies=settings_only)
def get_provider(s: ServicesDep, provider_id: Identifier):
    return registry(s).provider(provider_id).to_contract()


@router.put("/v1/model-providers/{provider_id}", dependencies=settings_only)
def put_provider(context: RequestContextDep, s: ServicesDep, provider_id: Identifier, body: ProviderBody):
    provider = ModelProvider(provider_id=provider_id, **body.provider.model_dump(), connection_version=1,
                             updated_at=datetime.now(UTC))
    return registry(s).put_provider(provider, body.credential).to_contract()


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
def put_model(context: RequestContextDep, s: ServicesDep, model_id: Identifier, body: ModelBody):
    """`model_version`, `settings_hash` and `availability` are computed by the registry."""
    fields = body.model.model_dump()
    model = RegisteredModel(model_id=model_id, model_version=1, availability={"state": "ready", "checked_at": None},
                            settings_hash="pending", **fields)
    return registry(s).put_model(model).to_contract()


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
    types not listed keep theirs. Returns every stored default."""
    service = registry(s)
    if len({item.task_type for item in body.defaults}) != len(body.defaults):
        raise model_error("INVALID_REQUEST", "a task type appears twice")
    for item in body.defaults:
        current = service.task_default(item.task_type)
        service.put_task_default(item.task_type, item.model_id, item.fallback_model_ids, context.actor,
                                 current.updated_at if current else None)
    return [item.to_contract() for item in service.store.get_task_defaults()]


# --- options for users (10.2 model-options) ------------------------------------------------------------------

USER_TASKS = UPLOAD_TASKS | QUESTION_TASKS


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
    ids = {item.model_id for item in options}
    return {"models": [{"model_id": item.model_id, "display_name": item.display_name,
                        "model_type": item.model_type.value,
                        "capabilities": [capability.value for capability in item.capabilities]} for item in options],
            "default_model_id": default.model_id if default and default.model_id in ids else None}
