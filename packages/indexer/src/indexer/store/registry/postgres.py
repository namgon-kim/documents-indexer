"""PostgreSQL ModelRegistryStore (schema `registry`)."""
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
from indexer.store.base import Clock, utc_now
from indexer.store.db import Database, jsonb
from indexer.store.errors import store_error
from indexer.store.registry.interface import (
    check_task_default,
    keeps_current,
    matches,
    next_model,
    next_provider,
    next_updated_at,
    validated,
    validation_applies,
)

_PROVIDER = """SELECT p.provider_id, p.display_name, p.enabled, p.updated_at, v.connection_version, v.provider_kind,
    v.base_url, v.credential_ref, v.data_location
    FROM {registry}.providers p JOIN {registry}.provider_versions v ON v.provider_id = p.provider_id"""
_MODEL = """SELECT m.model_id, m.enabled, m.availability, v.model_version, v.provider_id, v.model_type,
    v.provider_model_name, v.display_name, v.settings, v.capabilities, v.settings_hash
    FROM {registry}.models m JOIN {registry}.model_versions v ON v.model_id = m.model_id"""


def _provider(row: dict | None) -> ModelProvider | None:
    return ModelProvider.model_validate(row) if row else None


def _model(row: dict | None) -> RegisteredModel | None:
    return RegisteredModel.model_validate(row) if row else None


class PostgresModelRegistryStore:
    def __init__(self, db: Database, *, clock: Clock = utc_now):
        self._db, self._clock = db, clock

    # A locking read locks the base row on its own and reads the current version after the lock is held. A
    # `FOR UPDATE OF m` on the join would re-check the join after waiting (READ COMMITTED) with the version row
    # found before the wait: once the holder committed a new current version, a row that exists is not found.

    def _current_provider(self, conn, provider_id: str, lock: str = "") -> ModelProvider | None:
        if lock and not self._db.one(conn, f"SELECT 1 FROM {{registry}}.providers WHERE provider_id = %s {lock}",
                                     (provider_id,)):
            return None
        return _provider(self._db.one(conn, f"""{_PROVIDER} WHERE p.provider_id = %s
            AND v.connection_version = p.current_connection_version""", (provider_id,)))

    def _current_model(self, conn, model_id: str, lock: str = "") -> RegisteredModel | None:
        if lock and not self._db.one(conn, f"SELECT 1 FROM {{registry}}.models WHERE model_id = %s {lock}",
                                     (model_id,)):
            return None
        return _model(self._db.one(conn, f"{_MODEL} WHERE m.model_id = %s AND v.model_version = m.current_version",
                                   (model_id,)))

    def transaction(self):
        return self._db.transaction()

    def get_model_with_provider(self, model_id: ModelId) -> tuple[RegisteredModel | None, ModelProvider | None]:
        with self._db.transaction() as conn:  # one statement: one snapshot for the model and its connection
            row = self._db.one(conn, f"""SELECT to_jsonb(mm) AS model, to_jsonb(pp) AS provider
                FROM ({_MODEL} WHERE m.model_id = %s AND v.model_version = m.current_version) mm
                LEFT JOIN LATERAL ({_PROVIDER} WHERE p.provider_id = mm.provider_id
                    AND v.connection_version = p.current_connection_version) pp ON true""", (model_id,))
        if row is None:
            return None, None
        return _model(row["model"]), _provider(row["provider"])

    def lock_model(self, model_id: ModelId) -> RegisteredModel | None:
        with self._db.transaction() as conn:
            return self._current_model(conn, model_id, "FOR UPDATE")

    def lock_provider(self, provider_id: ProviderId, *, exclusive: bool) -> ModelProvider | None:
        with self._db.transaction() as conn:
            return self._current_provider(conn, provider_id, "FOR UPDATE" if exclusive else "FOR SHARE")

    def put_provider(self, provider: ModelProvider, *, create_only: bool = False) -> ModelProvider:
        with self._db.transaction() as conn:
            current = self._current_provider(conn, provider.provider_id, "FOR UPDATE")
            if current is None:
                stored, _ = next_provider(None, provider, self._clock())
                if self._db.run(conn, """INSERT INTO {registry}.providers (provider_id, current_connection_version,
                    display_name, enabled, updated_at) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (provider_id) DO NOTHING""",
                                (stored.provider_id, stored.connection_version, stored.display_name, stored.enabled,
                                 stored.updated_at)):
                    self._insert_provider_version(conn, stored)
                    return stored
                # A concurrent first registration won; apply this one as a change of the row it created.
                current = self._current_provider(conn, provider.provider_id, "FOR UPDATE")
            if create_only:
                raise store_error("STATE_VERSION_MISMATCH", "provider ID is already registered")
            stored, new_version = next_provider(current, provider, self._clock())
            if stored is current:
                return current
            self._db.run(conn, """UPDATE {registry}.providers SET current_connection_version = %s,
                display_name = %s, enabled = %s, updated_at = %s WHERE provider_id = %s""",
                         (stored.connection_version, stored.display_name, stored.enabled, stored.updated_at,
                          stored.provider_id))
            if new_version:
                self._insert_provider_version(conn, stored)
            return stored

    def _insert_provider_version(self, conn, stored: ModelProvider) -> None:
        self._db.run(conn, """INSERT INTO {registry}.provider_versions (provider_id, connection_version,
            provider_kind, base_url, credential_ref, data_location, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                     (stored.provider_id, stored.connection_version, stored.provider_kind, stored.base_url,
                      stored.credential_ref, stored.data_location, stored.updated_at))

    def get_provider(self, provider_id: ProviderId, connection_version: int | None = None) -> ModelProvider | None:
        with self._db.transaction() as conn:
            if connection_version is None:
                return self._current_provider(conn, provider_id)
            return _provider(self._db.one(conn, f"{_PROVIDER} WHERE p.provider_id = %s AND v.connection_version = %s",
                                          (provider_id, connection_version)))

    def put_model(self, model: RegisteredModel, *, create_only: bool = False) -> RegisteredModel:
        with self._db.transaction() as conn:  # lock order: provider, then model (as every registry write)
            if self._current_provider(conn, model.provider_id, "FOR SHARE") is None:
                raise store_error("PROVIDER_NOT_FOUND", "model refers to an unregistered provider")
            current = self._current_model(conn, model.model_id, "FOR UPDATE")
            if current is None:
                stored, _ = next_model(None, model)
                if self._db.run(conn, """INSERT INTO {registry}.models (model_id, current_version, enabled,
                    availability) VALUES (%s, %s, %s, %s) ON CONFLICT (model_id) DO NOTHING""",
                                (stored.model_id, stored.model_version, stored.enabled,
                                 jsonb(stored.availability.to_contract()))):
                    self._insert_model_version(conn, stored)
                    return stored
                # A concurrent first registration won; apply this one as a change of the row it created.
                current = self._current_model(conn, model.model_id, "FOR UPDATE")
            if create_only:
                raise store_error("STATE_VERSION_MISMATCH", "model ID is already registered")
            return self._update_model(conn, current, model)

    def _update_model(self, conn, current: RegisteredModel, model: RegisteredModel) -> RegisteredModel:
        stored, new_version = next_model(current, model)
        self._db.run(conn, """UPDATE {registry}.models SET current_version = %s, enabled = %s,
            availability = %s WHERE model_id = %s""",
                     (stored.model_version, stored.enabled, jsonb(stored.availability.to_contract()),
                      stored.model_id))
        if new_version:
            self._insert_model_version(conn, stored)
        return stored

    def record_validation(self, read: RegisteredModel, provider: ModelProvider, availability: ModelAvailability,
                          capabilities: list[ModelCapability] | None = None, *, connection_scoped: bool = False,
                          settings_hash: str | None = None) -> RegisteredModel | None:
        """The provider row is shared-locked and then the model row locked — the registry's one lock order
        (provider, then model), the same as a connection change that updates its models — so a concurrent
        disable, change, deletion or model validation either happens before (the result is discarded or, for a
        model-scoped failure, kept) or waits for this write, and never deadlocks with it."""
        with self._db.transaction() as conn:
            current_provider = self._current_provider(conn, read.provider_id, "FOR SHARE")
            current = self._current_model(conn, read.model_id, "FOR UPDATE")
            if not validation_applies(read, provider, current, current_provider):
                return None
            if keeps_current(current, availability, connection_scoped):
                return None
            return self._update_model(conn, current, validated(current, availability, capabilities, settings_hash))

    def _insert_model_version(self, conn, stored: RegisteredModel) -> None:
        self._db.run(conn, """INSERT INTO {registry}.model_versions (model_id, model_version, provider_id,
            model_type, provider_model_name, display_name, settings, capabilities, settings_hash, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                     (stored.model_id, stored.model_version, stored.provider_id, stored.model_type.value,
                      stored.provider_model_name, stored.display_name, jsonb(stored.settings),
                      jsonb([item.value for item in stored.capabilities]), stored.settings_hash, self._clock()))

    def get_model(self, model_ref: ModelRef | ModelId) -> RegisteredModel | None:
        with self._db.transaction() as conn:
            if not isinstance(model_ref, ModelRef):
                return self._current_model(conn, model_ref)
            return _model(self._db.one(conn, f"{_MODEL} WHERE m.model_id = %s AND v.model_version = %s",
                                       (model_ref.model_id, model_ref.model_version)))

    def list_providers(self) -> list[ModelProvider]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, f"""{_PROVIDER} WHERE v.connection_version = p.current_connection_version
                ORDER BY p.provider_id""")
            return [_provider(row) for row in rows]

    def list_models(self, model_type: ModelType | None = None, task_type: TaskType | None = None
                    ) -> list[RegisteredModel]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, f"{_MODEL} WHERE v.model_version = m.current_version ORDER BY m.model_id")
            return [model for model in map(_model, rows) if matches(model, model_type, task_type)]

    def read_configuration(self) -> tuple[list[ModelProvider], list[RegisteredModel], list[TaskModelDefault]]:
        with self._db.transaction() as conn:  # one statement: one snapshot for the three lists
            row = self._db.one(conn, f"""SELECT
                (SELECT coalesce(jsonb_agg(to_jsonb(pp) ORDER BY pp.provider_id), '[]'::jsonb)
                    FROM ({_PROVIDER} WHERE v.connection_version = p.current_connection_version) pp) AS providers,
                (SELECT coalesce(jsonb_agg(to_jsonb(mm) ORDER BY mm.model_id), '[]'::jsonb)
                    FROM ({_MODEL} WHERE v.model_version = m.current_version) mm) AS models,
                (SELECT coalesce(jsonb_agg(to_jsonb(d) ORDER BY d.task_type), '[]'::jsonb)
                    FROM {{registry}}.task_defaults d) AS defaults""")
        return ([_provider(item) for item in row["providers"]], [_model(item) for item in row["models"]],
                [TaskModelDefault.model_validate(item) for item in row["defaults"]])

    def get_task_defaults(self) -> list[TaskModelDefault]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, "SELECT * FROM {registry}.task_defaults ORDER BY task_type")
            return [TaskModelDefault.model_validate(row) for row in rows]

    def put_task_defaults_all(self, items: list[tuple[TaskModelDefault, datetime | None]]
                              ) -> list[TaskModelDefault]:
        with self._db.transaction():  # the writes below join it: one fails, none is kept
            # One lock order for every caller: task types in order, and the models of all of them first.
            ids = sorted({model_id for default, _ in items for model_id in (default.model_id,
                                                                             *default.fallback_model_ids)})
            with self._db.transaction() as conn:
                self._db.all(conn, "SELECT model_id FROM {registry}.models WHERE model_id = ANY(%s) "
                                   "ORDER BY model_id FOR SHARE", (ids,))
            ordered = sorted(items, key=lambda item: item[0].task_type.value)
            return [self.put_task_defaults(default, expected) for default, expected in ordered]

    def put_task_defaults(self, default: TaskModelDefault, expected_updated_at: datetime | None
                          ) -> TaskModelDefault:
        """Create when `expected_updated_at` is None, else replace the row the caller read. The condition is
        in the write itself, so of two writers with the same expectation exactly one succeeds."""
        with self._db.transaction() as conn:
            row = self._db.one(conn, "SELECT * FROM {registry}.task_defaults WHERE task_type = %s",
                               (default.task_type.value,))
            ids = [default.model_id, *default.fallback_model_ids]
            known = {item["model_id"] for item in self._db.all(
                conn, "SELECT model_id FROM {registry}.models WHERE model_id = ANY(%s) ORDER BY model_id FOR SHARE",
                (ids,))}  # in `model_id` order, like a connection change locks its models: no lock cycle
            current = row and TaskModelDefault.model_validate(row)
            check_task_default(current, expected_updated_at, known, default)
            stored = default.model_copy(update={"updated_at": next_updated_at(current, self._clock())})
            values = (stored.model_id, jsonb(list(stored.fallback_model_ids)),
                      jsonb(stored.page_ocr.to_contract() if stored.page_ocr is not None else None),
                      jsonb(stored.updated_by.to_contract()), stored.updated_at, stored.task_type.value)
            if expected_updated_at is None:
                written = self._db.run(conn, """INSERT INTO {registry}.task_defaults (model_id, fallback_model_ids,
                    page_ocr, updated_by, updated_at, task_type) VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (task_type) DO NOTHING""", values)
            else:
                written = self._db.run(conn, """UPDATE {registry}.task_defaults SET model_id = %s,
                    fallback_model_ids = %s, page_ocr = %s, updated_by = %s, updated_at = %s
                    WHERE task_type = %s AND updated_at = %s""", (*values, expected_updated_at))
            if not written:
                raise store_error("STATE_VERSION_MISMATCH", "task default changed; read it again")
            return stored

    def clear_task_default(self, task_type: TaskType, expected_updated_at: datetime) -> None:
        with self._db.transaction() as conn:
            if not self._db.run(conn, """DELETE FROM {registry}.task_defaults
                WHERE task_type = %s AND updated_at = %s""", (task_type.value, expected_updated_at)):
                raise store_error("STATE_VERSION_MISMATCH", "task default changed; read it again")

    def delete_model(self, model_id: ModelId) -> None:
        """The model row is locked first; `put_task_defaults` reads models `FOR SHARE`, so a default cannot
        start referring to the model while it is being deleted."""
        with self._db.transaction() as conn:
            if not self._db.one(conn, "SELECT 1 FROM {registry}.models WHERE model_id = %s FOR UPDATE", (model_id,)):
                raise store_error("MODEL_NOT_FOUND", "model is not registered")
            if self._db.one(conn, """SELECT 1 FROM {registry}.task_defaults WHERE model_id = %s
                OR fallback_model_ids ? %s LIMIT 1""", (model_id, model_id)):
                raise store_error("MODEL_IN_USE", "a task default refers to the model; disable it instead")
            self._db.run(conn, "DELETE FROM {registry}.model_versions WHERE model_id = %s", (model_id,))
            self._db.run(conn, "DELETE FROM {registry}.models WHERE model_id = %s", (model_id,))

    def delete_provider(self, provider_id: ProviderId) -> None:
        with self._db.transaction() as conn:
            if not self._db.one(conn, "SELECT 1 FROM {registry}.providers WHERE provider_id = %s FOR UPDATE",
                                (provider_id,)):
                raise store_error("PROVIDER_NOT_FOUND", "provider is not registered")
            if self._db.one(conn, "SELECT 1 FROM {registry}.model_versions WHERE provider_id = %s LIMIT 1",
                            (provider_id,)):
                raise store_error("MODEL_IN_USE", "a registered model refers to the provider; disable it instead")
            self._db.run(conn, "DELETE FROM {registry}.provider_versions WHERE provider_id = %s", (provider_id,))
            self._db.run(conn, "DELETE FROM {registry}.providers WHERE provider_id = %s", (provider_id,))
