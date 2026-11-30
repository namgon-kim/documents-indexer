"""In-memory ModelRegistryStore."""
from datetime import datetime

from indexer.contract.common import ModelId, ProviderId
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.contract.model_registry import ModelProvider, ModelType, RegisteredModel, TaskModelDefault
from indexer.store.base import Clock, MemoryDatabase, utc_now
from indexer.store.errors import store_error
from indexer.store.registry.interface import (
    CURRENT_MODEL_FIELDS,
    CURRENT_PROVIDER_FIELDS,
    check_task_default,
    matches,
    next_model,
    next_provider,
    next_updated_at,
)

PROVIDERS = "registry.provider_versions"  # (provider_id, connection_version) → ModelProvider
CURRENT_PROVIDERS = "registry.providers"  # provider_id → current ModelProvider
MODELS = "registry.model_versions"
CURRENT_MODELS = "registry.models"
TASK_DEFAULTS = "registry.task_defaults"


class MemoryModelRegistryStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def put_provider(self, provider: ModelProvider) -> ModelProvider:
        with self._db.transaction():
            stored, new_version = next_provider(self._db.table(CURRENT_PROVIDERS).get(provider.provider_id), provider,
                                                self._clock())
            if new_version:
                self._db.table(PROVIDERS)[(stored.provider_id, stored.connection_version)] = stored
            self._db.table(CURRENT_PROVIDERS)[stored.provider_id] = stored
            return stored

    def get_provider(self, provider_id: ProviderId, connection_version: int | None = None) -> ModelProvider | None:
        with self._db.transaction():
            current = self._db.table(CURRENT_PROVIDERS).get(provider_id)
            if current is None or connection_version is None:
                return current
            version = self._db.table(PROVIDERS).get((provider_id, connection_version))
            return version and version.model_copy(
                update={name: getattr(current, name) for name in (*CURRENT_PROVIDER_FIELDS, "updated_at")})

    def put_model(self, model: RegisteredModel) -> RegisteredModel:
        with self._db.transaction():
            if model.provider_id not in self._db.table(CURRENT_PROVIDERS):
                raise store_error("PROVIDER_NOT_FOUND", "model refers to an unregistered provider")
            stored, new_version = next_model(self._db.table(CURRENT_MODELS).get(model.model_id), model)
            if new_version:
                self._db.table(MODELS)[(stored.model_id, stored.model_version)] = stored
            self._db.table(CURRENT_MODELS)[stored.model_id] = stored
            return stored

    def get_model(self, model_ref: ModelRef | ModelId) -> RegisteredModel | None:
        with self._db.transaction():
            model_id = model_ref.model_id if isinstance(model_ref, ModelRef) else model_ref
            current = self._db.table(CURRENT_MODELS).get(model_id)
            if current is None or not isinstance(model_ref, ModelRef):
                return current
            version = self._db.table(MODELS).get((model_id, model_ref.model_version))
            return version and version.model_copy(
                update={name: getattr(current, name) for name in CURRENT_MODEL_FIELDS})

    def list_models(self, model_type: ModelType | None = None, task_type: TaskType | None = None
                    ) -> list[RegisteredModel]:
        with self._db.transaction():
            return [model for _, model in sorted(self._db.table(CURRENT_MODELS).items())
                    if matches(model, model_type, task_type)]

    def get_task_defaults(self) -> list[TaskModelDefault]:
        with self._db.transaction():
            return [default for _, default in sorted(self._db.table(TASK_DEFAULTS).items())]

    def put_task_defaults(self, default: TaskModelDefault, expected_updated_at: datetime | None
                          ) -> TaskModelDefault:
        with self._db.transaction():
            current = self._db.table(TASK_DEFAULTS).get(default.task_type)
            check_task_default(current, expected_updated_at, set(self._db.table(CURRENT_MODELS)), default)
            stored = default.model_copy(update={"updated_at": next_updated_at(current, self._clock())})
            self._db.table(TASK_DEFAULTS)[default.task_type] = stored
            return stored
