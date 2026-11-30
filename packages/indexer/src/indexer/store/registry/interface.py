"""ModelRegistryStore (contract 1.10, 4.5; plan F-03 registry.*).

- Provider connection versions and model versions are immutable rows. `put_provider` raises
  `connection_version` when a connection field changes; `put_model` raises `model_version` when a setting
  changes. `enabled`, `availability` and the provider's `display_name` are current values, not versions.
- Only `credential_ref` is stored. Credentials themselves never reach this store (unknown input keys such as
  an API key are dropped by the contract model).
- Task defaults are created (`expected_updated_at = None`) or replaced by compare-and-swap on the
  `updated_at` the caller read; each replacement moves `updated_at` forward.
- Model validation (adapter registration, capability checks, policy) is `model_registry`'s job (plan F-06).
- `delete_model`/`delete_provider` remove a model or connection with all its version rows. Contract 1.10 refuses
  deletion while task defaults, processing history or publications refer to it (`MODEL_IN_USE`); the store
  enforces the references it holds (task defaults, models of a provider) and `model_registry` checks the rest
  before calling.
"""
from datetime import datetime, timedelta
from typing import Protocol

from indexer.contract.common import ModelId, ProviderId
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.contract.model_registry import (
    TASK_MODEL_REQUIREMENTS,
    ModelProvider,
    ModelType,
    RegisteredModel,
    TaskModelDefault,
)
from indexer.store.errors import store_error

CONNECTION_FIELDS = ("provider_kind", "base_url", "credential_ref", "data_location")
CURRENT_PROVIDER_FIELDS = ("display_name", "enabled")
MODEL_VERSION_FIELDS = ("provider_id", "model_type", "provider_model_name", "display_name", "settings",
                        "capabilities", "settings_hash")
CURRENT_MODEL_FIELDS = ("enabled", "availability")


def _values(model, fields: tuple[str, ...]) -> dict:
    return {name: value for name, value in model.model_dump(mode="json").items() if name in fields}


def next_provider(current: ModelProvider | None, provider: ModelProvider, now: datetime
                  ) -> tuple[ModelProvider, bool]:
    """The provider to store and whether a new connection version row is needed."""
    if current is None:
        return provider.model_copy(update={"connection_version": 1, "updated_at": now}), True
    new_version = _values(current, CONNECTION_FIELDS) != _values(provider, CONNECTION_FIELDS)
    if not new_version and _values(current, CURRENT_PROVIDER_FIELDS) == _values(provider, CURRENT_PROVIDER_FIELDS):
        return current, False
    version = current.connection_version + (1 if new_version else 0)
    return provider.model_copy(update={"connection_version": version, "updated_at": now}), new_version


def next_model(current: RegisteredModel | None, model: RegisteredModel) -> tuple[RegisteredModel, bool]:
    if current is None:
        return model.model_copy(update={"model_version": 1}), True
    new_version = _values(current, MODEL_VERSION_FIELDS) != _values(model, MODEL_VERSION_FIELDS)
    version = current.model_version + (1 if new_version else 0)
    return model.model_copy(update={"model_version": version}), new_version


def matches(model: RegisteredModel, model_type: ModelType | None, task_type: TaskType | None) -> bool:
    if model_type is not None and model.model_type != model_type:
        return False
    if task_type is not None:
        types, capabilities = TASK_MODEL_REQUIREMENTS[task_type]
        return model.model_type in types and capabilities <= set(model.capabilities)
    return True


def check_task_default(current: TaskModelDefault | None, expected_updated_at: datetime | None,
                       known_models: set[str], default: TaskModelDefault) -> None:
    if (current.updated_at if current else None) != expected_updated_at:
        raise store_error("STATE_VERSION_MISMATCH", "task default changed; read it again")
    for model_id in (default.model_id, *default.fallback_model_ids):
        if model_id not in known_models:
            raise store_error("MODEL_NOT_FOUND", "task default refers to an unregistered model")


def default_refers(default: TaskModelDefault, model_id: str) -> bool:
    return model_id == default.model_id or model_id in default.fallback_model_ids


def next_updated_at(current: TaskModelDefault | None, now: datetime) -> datetime:
    """`updated_at` is the compare-and-swap version of a task default, so a replacement always moves it."""
    if current is None or now > current.updated_at:
        return now
    return current.updated_at + timedelta(microseconds=1)


class ModelRegistryStore(Protocol):
    def put_provider(self, provider: ModelProvider) -> ModelProvider:
        """`connection_version` and `updated_at` are assigned by the store."""
    def get_provider(self, provider_id: ProviderId, connection_version: int | None = None) -> ModelProvider | None:
        """A past connection version carries the provider's current `display_name` and `enabled`."""
    def put_model(self, model: RegisteredModel) -> RegisteredModel:
        """`model_version` is assigned by the store. `PROVIDER_NOT_FOUND` for an unknown provider."""
    def get_model(self, model_ref: ModelRef | ModelId) -> RegisteredModel | None:
        """A `ModelRef` reads that version; a bare id reads the current version."""
    def list_models(self, model_type: ModelType | None = None, task_type: TaskType | None = None
                    ) -> list[RegisteredModel]: ...
    def get_task_defaults(self) -> list[TaskModelDefault]: ...
    def delete_model(self, model_id: ModelId) -> None:
        """`MODEL_NOT_FOUND` when absent, `MODEL_IN_USE` while a task default refers to it."""
    def delete_provider(self, provider_id: ProviderId) -> None:
        """`PROVIDER_NOT_FOUND` when absent, `MODEL_IN_USE` while any model version refers to it."""
    def put_task_defaults(self, default: TaskModelDefault, expected_updated_at: datetime | None
                          ) -> TaskModelDefault: ...
