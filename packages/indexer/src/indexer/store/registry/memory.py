"""In-memory ModelRegistryStore."""
from datetime import datetime

from indexer.contract.common import ModelId, ProviderId
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.contract.model_registry import (
    ModelAvailability,
    ModelCapability,
    ModelProvider,
    ModelType,
    RegisteredModel,
    TaskModelDefault,
)
from indexer.store.base import Clock, MemoryDatabase, utc_now
from indexer.store.errors import store_error
from indexer.store.registry.interface import (
    CURRENT_MODEL_FIELDS,
    CURRENT_PROVIDER_FIELDS,
    check_task_default,
    default_refers,
    keeps_current,
    matches,
    next_model,
    next_provider,
    next_updated_at,
    validated,
    validation_applies,
)

PROVIDERS = "registry.provider_versions"  # (provider_id, connection_version) → ModelProvider
CURRENT_PROVIDERS = "registry.providers"  # provider_id → current ModelProvider
MODELS = "registry.model_versions"
CURRENT_MODELS = "registry.models"
TASK_DEFAULTS = "registry.task_defaults"


class MemoryModelRegistryStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    def transaction(self):
        return self._db.transaction()

    def get_model_with_provider(self, model_id: ModelId) -> tuple[RegisteredModel | None, ModelProvider | None]:
        with self._db.transaction():  # one transaction at a time: a consistent pair
            model = self._db.table(CURRENT_MODELS).get(model_id)
            return model, self._db.table(CURRENT_PROVIDERS).get(model.provider_id) if model else None

    def lock_model(self, model_id: ModelId) -> RegisteredModel | None:
        with self._db.transaction():  # the memory database serializes whole transactions
            return self._db.table(CURRENT_MODELS).get(model_id)

    def lock_provider(self, provider_id: ProviderId, *, exclusive: bool) -> ModelProvider | None:
        with self._db.transaction():  # the memory database serializes whole transactions
            return self._db.table(CURRENT_PROVIDERS).get(provider_id)

    def put_provider(self, provider: ModelProvider, *, create_only: bool = False) -> ModelProvider:
        with self._db.transaction():
            if create_only and provider.provider_id in self._db.table(CURRENT_PROVIDERS):
                raise store_error("STATE_VERSION_MISMATCH", "provider ID is already registered")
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

    def list_providers(self) -> list[ModelProvider]:
        with self._db.transaction():
            return [provider for _, provider in sorted(self._db.table(CURRENT_PROVIDERS).items())]

    def put_model(self, model: RegisteredModel, *, create_only: bool = False) -> RegisteredModel:
        with self._db.transaction():
            if model.provider_id not in self._db.table(CURRENT_PROVIDERS):
                raise store_error("PROVIDER_NOT_FOUND", "model refers to an unregistered provider")
            if create_only and model.model_id in self._db.table(CURRENT_MODELS):
                raise store_error("STATE_VERSION_MISMATCH", "model ID is already registered")
            stored, new_version = next_model(self._db.table(CURRENT_MODELS).get(model.model_id), model)
            if new_version:
                self._db.table(MODELS)[(stored.model_id, stored.model_version)] = stored
            self._db.table(CURRENT_MODELS)[stored.model_id] = stored
            return stored

    def record_validation(self, read: RegisteredModel, provider: ModelProvider, availability: ModelAvailability,
                          capabilities: list[ModelCapability] | None = None, *, connection_scoped: bool = False,
                          settings_hash: str | None = None) -> RegisteredModel | None:
        with self._db.transaction():
            current = self._db.table(CURRENT_MODELS).get(read.model_id)
            if not validation_applies(read, provider, current,
                                      self._db.table(CURRENT_PROVIDERS).get(read.provider_id)):
                return None
            if keeps_current(current, availability, connection_scoped):
                return None
            return self.put_model(validated(current, availability, capabilities, settings_hash))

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

    def read_configuration(self) -> tuple[list[ModelProvider], list[RegisteredModel], list[TaskModelDefault]]:
        with self._db.transaction():  # the memory database serializes whole transactions: one snapshot
            return ([provider for _, provider in sorted(self._db.table(CURRENT_PROVIDERS).items())],
                    [model for _, model in sorted(self._db.table(CURRENT_MODELS).items())],
                    [default for _, default in sorted(self._db.table(TASK_DEFAULTS).items())])

    def put_task_defaults_all(self, items: list[tuple[TaskModelDefault, datetime | None]]
                              ) -> list[TaskModelDefault]:
        with self._db.transaction():  # the writes below join it: one fails, none is kept
            return [self.put_task_defaults(default, expected)
                    for default, expected in sorted(items, key=lambda item: item[0].task_type.value)]

    def put_task_defaults(self, default: TaskModelDefault, expected_updated_at: datetime | None
                          ) -> TaskModelDefault:
        with self._db.transaction():
            current = self._db.table(TASK_DEFAULTS).get(default.task_type)
            check_task_default(current, expected_updated_at, set(self._db.table(CURRENT_MODELS)), default)
            stored = default.model_copy(update={"updated_at": next_updated_at(current, self._clock())})
            self._db.table(TASK_DEFAULTS)[default.task_type] = stored
            return stored

    def clear_task_default(self, task_type: TaskType, expected_updated_at: datetime) -> None:
        with self._db.transaction():
            defaults = self._db.table(TASK_DEFAULTS)
            current = defaults.get(task_type)
            if current is None or current.updated_at != expected_updated_at:
                raise store_error("STATE_VERSION_MISMATCH", "task default changed; read it again")
            del defaults[task_type]

    def delete_model(self, model_id: ModelId) -> None:
        with self._db.transaction():
            if model_id not in self._db.table(CURRENT_MODELS):
                raise store_error("MODEL_NOT_FOUND", "model is not registered")
            if any(default_refers(item, model_id) for item in self._db.table(TASK_DEFAULTS).values()):
                raise store_error("MODEL_IN_USE", "a task default refers to the model; disable it instead")
            del self._db.table(CURRENT_MODELS)[model_id]
            versions = self._db.table(MODELS)
            for key in [key for key in versions if key[0] == model_id]:
                del versions[key]

    def delete_provider(self, provider_id: ProviderId) -> None:
        with self._db.transaction():
            if provider_id not in self._db.table(CURRENT_PROVIDERS):
                raise store_error("PROVIDER_NOT_FOUND", "provider is not registered")
            if any(model.provider_id == provider_id for model in self._db.table(MODELS).values()):
                raise store_error("MODEL_IN_USE", "a registered model refers to the provider; disable it instead")
            del self._db.table(CURRENT_PROVIDERS)[provider_id]
            versions = self._db.table(PROVIDERS)
            for key in [key for key in versions if key[0] == provider_id]:
                del versions[key]
