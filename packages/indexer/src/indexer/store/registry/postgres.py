"""PostgreSQL ModelRegistryStore (schema `registry`)."""
from datetime import datetime

from indexer.contract.common import ModelId, ProviderId
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.contract.model_registry import ModelProvider, ModelType, RegisteredModel, TaskModelDefault
from indexer.store.base import Clock, utc_now
from indexer.store.db import Database, jsonb
from indexer.store.errors import store_error
from indexer.store.registry.interface import check_task_default, matches, next_model, next_provider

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

    def _current_provider(self, conn, provider_id: str, lock: str = "") -> ModelProvider | None:
        return _provider(self._db.one(conn, f"""{_PROVIDER} WHERE p.provider_id = %s
            AND v.connection_version = p.current_connection_version {lock}""", (provider_id,)))

    def _current_model(self, conn, model_id: str, lock: str = "") -> RegisteredModel | None:
        return _model(self._db.one(conn, f"{_MODEL} WHERE m.model_id = %s AND v.model_version = m.current_version {lock}",
                                   (model_id,)))

    def put_provider(self, provider: ModelProvider) -> ModelProvider:
        with self._db.transaction() as conn:
            current = self._current_provider(conn, provider.provider_id, "FOR UPDATE OF p")
            stored, new_version = next_provider(current, provider, self._clock())
            if stored is current:
                return current
            if current is None:
                self._db.run(conn, """INSERT INTO {registry}.providers (provider_id, current_connection_version,
                    display_name, enabled, updated_at) VALUES (%s, %s, %s, %s, %s)""",
                             (stored.provider_id, stored.connection_version, stored.display_name, stored.enabled,
                              stored.updated_at))
            else:
                self._db.run(conn, """UPDATE {registry}.providers SET current_connection_version = %s,
                    display_name = %s, enabled = %s, updated_at = %s WHERE provider_id = %s""",
                             (stored.connection_version, stored.display_name, stored.enabled, stored.updated_at,
                              stored.provider_id))
            if new_version:
                self._db.run(conn, """INSERT INTO {registry}.provider_versions (provider_id, connection_version,
                    provider_kind, base_url, credential_ref, data_location, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                             (stored.provider_id, stored.connection_version, stored.provider_kind, stored.base_url,
                              stored.credential_ref, stored.data_location, stored.updated_at))
            return stored

    def get_provider(self, provider_id: ProviderId, connection_version: int | None = None) -> ModelProvider | None:
        with self._db.transaction() as conn:
            if connection_version is None:
                return self._current_provider(conn, provider_id)
            return _provider(self._db.one(conn, f"{_PROVIDER} WHERE p.provider_id = %s AND v.connection_version = %s",
                                          (provider_id, connection_version)))

    def put_model(self, model: RegisteredModel) -> RegisteredModel:
        with self._db.transaction() as conn:
            if self._current_provider(conn, model.provider_id) is None:
                raise store_error("PROVIDER_NOT_FOUND", "model refers to an unregistered provider")
            current = self._current_model(conn, model.model_id, "FOR UPDATE OF m")
            stored, new_version = next_model(current, model)
            availability = jsonb(stored.availability.to_contract())
            if current is None:
                self._db.run(conn, """INSERT INTO {registry}.models (model_id, current_version, enabled, availability)
                    VALUES (%s, %s, %s, %s)""", (stored.model_id, stored.model_version, stored.enabled, availability))
            else:
                self._db.run(conn, """UPDATE {registry}.models SET current_version = %s, enabled = %s,
                    availability = %s WHERE model_id = %s""",
                             (stored.model_version, stored.enabled, availability, stored.model_id))
            if new_version:
                self._db.run(conn, """INSERT INTO {registry}.model_versions (model_id, model_version, provider_id,
                    model_type, provider_model_name, display_name, settings, capabilities, settings_hash, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                             (stored.model_id, stored.model_version, stored.provider_id, stored.model_type.value,
                              stored.provider_model_name, stored.display_name, jsonb(stored.settings),
                              jsonb([item.value for item in stored.capabilities]), stored.settings_hash,
                              self._clock()))
            return stored

    def get_model(self, model_ref: ModelRef | ModelId) -> RegisteredModel | None:
        with self._db.transaction() as conn:
            if not isinstance(model_ref, ModelRef):
                return self._current_model(conn, model_ref)
            return _model(self._db.one(conn, f"{_MODEL} WHERE m.model_id = %s AND v.model_version = %s",
                                       (model_ref.model_id, model_ref.model_version)))

    def list_models(self, model_type: ModelType | None = None, task_type: TaskType | None = None
                    ) -> list[RegisteredModel]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, f"{_MODEL} WHERE v.model_version = m.current_version ORDER BY m.model_id")
            return [model for model in map(_model, rows) if matches(model, model_type, task_type)]

    def get_task_defaults(self) -> list[TaskModelDefault]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, "SELECT * FROM {registry}.task_defaults ORDER BY task_type")
            return [TaskModelDefault.model_validate(row) for row in rows]

    def put_task_defaults(self, default: TaskModelDefault, expected_updated_at: datetime | None
                          ) -> TaskModelDefault:
        with self._db.transaction() as conn:
            row = self._db.one(conn, "SELECT * FROM {registry}.task_defaults WHERE task_type = %s FOR UPDATE",
                               (default.task_type.value,))
            ids = [default.model_id, *default.fallback_model_ids]
            known = {item["model_id"] for item in self._db.all(
                conn, "SELECT model_id FROM {registry}.models WHERE model_id = ANY(%s)", (ids,))}
            check_task_default(row and TaskModelDefault.model_validate(row), expected_updated_at, known, default)
            stored = default.model_copy(update={"updated_at": self._clock()})
            self._db.run(conn, """INSERT INTO {registry}.task_defaults (task_type, model_id, fallback_model_ids,
                updated_by, updated_at) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (task_type) DO UPDATE SET model_id = EXCLUDED.model_id,
                fallback_model_ids = EXCLUDED.fallback_model_ids, updated_by = EXCLUDED.updated_by,
                updated_at = EXCLUDED.updated_at""",
                         (stored.task_type.value, stored.model_id, jsonb(list(stored.fallback_model_ids)),
                          jsonb(stored.updated_by.to_contract()), stored.updated_at))
            return stored
