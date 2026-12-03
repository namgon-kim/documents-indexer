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
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import Protocol

from indexer.contract.common import ModelId, ProviderId
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.contract.model_registry import (
    TASK_MODEL_REQUIREMENTS,
    ModelAvailability,
    ModelCapability,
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
    """The provider to store and whether a new connection version row is needed. A replaced credential has a
    new reference (`SecretWriter.store`), so it is a new connection version: a validation of the old
    credential that finishes later no longer matches (`validation_applies`)."""
    if current is None:
        return provider.model_copy(update={"connection_version": 1, "updated_at": now}), True
    new_version = _values(current, CONNECTION_FIELDS) != _values(provider, CONNECTION_FIELDS)
    if not new_version and _values(current, CURRENT_PROVIDER_FIELDS) == _values(provider, CURRENT_PROVIDER_FIELDS):
        return current, False
    version = current.connection_version + (1 if new_version else 0)
    updated_at = max(now, current.updated_at + timedelta(microseconds=1))
    return provider.model_copy(update={"connection_version": version, "updated_at": updated_at}), new_version


def next_model(current: RegisteredModel | None, model: RegisteredModel) -> tuple[RegisteredModel, bool]:
    if current is None:
        return model.model_copy(update={"model_version": 1}), True
    new_version = _values(current, MODEL_VERSION_FIELDS) != _values(model, MODEL_VERSION_FIELDS)
    version = current.model_version + (1 if new_version else 0)
    return model.model_copy(update={"model_version": version}), new_version


def validation_applies(read: RegisteredModel, provider: ModelProvider, current: RegisteredModel | None,
                       current_provider: ModelProvider | None) -> bool:
    """A validation result is stored only while the model and connection it checked are still current: the
    model exists with the same `model_version` and `enabled`, and its connection has the same
    `connection_version` and `enabled`. Otherwise the result belongs to settings that changed meanwhile."""
    return (current is not None and current_provider is not None
            and current.model_version == read.model_version and current.enabled == read.enabled
            and current.provider_id == provider.provider_id
            and current_provider.connection_version == provider.connection_version
            and current_provider.enabled == provider.enabled)


def model_scoped_failure(availability: ModelAvailability) -> bool:
    """The availability records a failed validation of the model's own settings (`details.scope = model`),
    not of its connection."""
    error = availability.error
    return (availability.state == "misconfigured" and error is not None
            and (error.details or {}).get("scope") == "model")


def keeps_current(current: RegisteredModel, availability: ModelAvailability, connection_scoped: bool) -> bool:
    """A connection-scoped result (connection check, connection change) neither sets nor clears a model's own
    settings failure; only `disabled` (the model cannot be called at all) replaces it. Decided on the current
    row inside the locked update, so a model validation recorded after the caller read is kept."""
    return connection_scoped and model_scoped_failure(current.availability) and availability.state != "disabled"


def validated(current: RegisteredModel, availability: ModelAvailability,
              capabilities: list[ModelCapability] | None, settings_hash: str | None = None) -> RegisteredModel:
    """The current model with only the validation fields replaced. `settings_hash`: the hash of the model as it
    runs on its provider's current connection (a connection change); a different one makes a new model version,
    so earlier versions keep the hash they ran with."""
    update: dict = {"availability": availability}
    if capabilities is not None:
        update["capabilities"] = capabilities
    if settings_hash is not None:
        update["settings_hash"] = settings_hash
    return current.model_copy(update=update)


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
    def transaction(self) -> AbstractContextManager:
        """The store's transaction: the writes inside it (a connection and its models' state) commit together."""

    def get_model_with_provider(self, model_id: ModelId) -> tuple[RegisteredModel | None, ModelProvider | None]:
        """The current model and its provider's current connection as of one moment (one statement, one
        snapshot): a connection change commits the provider and its models together, so the pair a call runs
        with always belongs together (`settings_hash` and the connection it was computed on)."""

    def lock_model(self, model_id: ModelId) -> RegisteredModel | None:
        """The current model, locked for update until the caller's transaction ends (after its provider's lock):
        a model write reads what it writes from under this lock, so a concurrent write is never undone."""

    def lock_provider(self, provider_id: ProviderId, *, exclusive: bool) -> ModelProvider | None:
        """The current connection, locked until the caller's transaction ends: `exclusive` for a change of the
        connection, shared for a model write that depends on it. Lock order of every registry write: the
        provider, then its models."""

    def put_provider(self, provider: ModelProvider, *, create_only: bool = False) -> ModelProvider:
        """`connection_version` and `updated_at` are assigned by the store."""
    def get_provider(self, provider_id: ProviderId, connection_version: int | None = None) -> ModelProvider | None:
        """A past connection version carries the provider's current `display_name` and `enabled`."""
    def list_providers(self) -> list[ModelProvider]:
        """Current connections in `provider_id` order (settings screen)."""

    def put_model(self, model: RegisteredModel, *, create_only: bool = False) -> RegisteredModel:
        """`model_version` is assigned by the store. `PROVIDER_NOT_FOUND` for an unknown provider."""
    def record_validation(self, read: RegisteredModel, provider: ModelProvider, availability: ModelAvailability,
                          capabilities: list[ModelCapability] | None = None, *, connection_scoped: bool = False,
                          settings_hash: str | None = None) -> RegisteredModel | None:
        """Store a validation result (availability, and confirmed capabilities when given) on the current model
        only, compare-and-swap on what the validation read (`validation_applies`). Returns None, writing
        nothing, when the model was deleted, disabled or changed or its connection changed meanwhile. Also the
        only way to change `availability` alone (a connection change, R12-1). `connection_scoped` results keep
        a current model-scoped failure (`keeps_current`, R14-1) and also return None."""
    def get_model(self, model_ref: ModelRef | ModelId) -> RegisteredModel | None:
        """A `ModelRef` reads that version; a bare id reads the current version."""
    def list_models(self, model_type: ModelType | None = None, task_type: TaskType | None = None
                    ) -> list[RegisteredModel]: ...
    def get_task_defaults(self) -> list[TaskModelDefault]: ...
    def read_configuration(self) -> tuple[list[ModelProvider], list[RegisteredModel], list[TaskModelDefault]]:
        """The current connections, models and task defaults read at one point in time (one snapshot), so a
        concurrent change never shows half applied."""
    def clear_task_default(self, task_type: TaskType, expected_updated_at: datetime) -> None:
        """Remove only the task default revision the caller read."""
    def delete_model(self, model_id: ModelId) -> None:
        """`MODEL_NOT_FOUND` when absent, `MODEL_IN_USE` while a task default refers to it."""
    def delete_provider(self, provider_id: ProviderId) -> None:
        """`PROVIDER_NOT_FOUND` when absent, `MODEL_IN_USE` while any model version refers to it."""
    def put_task_defaults(self, default: TaskModelDefault, expected_updated_at: datetime | None
                          ) -> TaskModelDefault: ...
    def put_task_defaults_all(self, items: list[tuple[TaskModelDefault, datetime | None]]
                              ) -> list[TaskModelDefault]:
        """Several task defaults (`put_task_defaults` each) in one transaction: all are written or none."""
