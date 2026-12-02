"""Model settings endpoints (contract 1.10, 10.2): providers, models, task defaults and model options over the
memory and PostgreSQL registry stores, with a mock HTTP transport (no provider is reached)."""
import logging

import httpx
import pytest
from indexer.config import Config
from indexer.model_gateway.adapters import ProviderAdapters
from indexer.model_registry.secrets import (
    EnvironmentSecretProvider,
    MountedFileSecretProvider,
    SchemeSecretProvider,
)
from indexer.model_registry.service import ModelRegistryService
from indexer.store.registry.memory import MemoryModelRegistryStore
from indexer.store.registry.postgres import PostgresModelRegistryStore

from apps.api.main import create_app
from tests.support.api import Api, error_of, signed_in
from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, memory_world, postgres_world
from tests.support.models import SECRET, Http

world = implementations(memory=memory_world, postgres=postgres_world)


@pytest.fixture
def api(world, tmp_path):
    db = world.stores.db
    store = MemoryModelRegistryStore(db) if hasattr(db, "tables") else PostgresModelRegistryStore(db)
    files = MountedFileSecretProvider(tmp_path / "secrets")
    adapters = ProviderAdapters(httpx.Client(transport=httpx.MockTransport(Http().handler)))
    registry = ModelRegistryService(store, adapters, SchemeSecretProvider(EnvironmentSecretProvider({}), files),
                                    secret_writer=files)
    app = create_app(Config(tmp_path / "data", access_key="k" * 32, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion, models=registry)
    client, csrf = signed_in(app)
    yield Api(client, csrf)
    client.__exit__(None, None, None)


PROVIDER = {"provider_kind": "openai_compatible", "display_name": "외부 LLM", "base_url": "https://llm.example/v1",
            "data_location": "external", "enabled": True}


def test_provider_credentials_are_write_only(api, caplog):
    caplog.set_level(logging.DEBUG)
    created = api.send("PUT", "/v1/model-providers/ext", ADMIN, provider=PROVIDER, credential=SECRET)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["credential_ref"] and body["connection_version"] == 1
    changed = api.send("PUT", "/v1/model-providers/ext", ADMIN, provider=PROVIDER | {"display_name": "LLM"})
    assert changed.json()["credential_ref"] == body["credential_ref"]  # omitted credential keeps the current one
    validated = api.send("POST", "/v1/model-providers/ext/validate", ADMIN)
    listed = api.client.get("/v1/model-providers", headers=api.headers())
    single = api.client.get("/v1/model-providers/ext", headers=api.headers())
    for response in (created, changed, validated, listed, single):
        assert response.status_code == 200 and SECRET not in response.text
    assert SECRET not in caplog.text
    assert [item["provider_id"] for item in listed.json()["providers"]] == ["ext"]
    error_of(api.client.get("/v1/model-providers/none", headers=api.headers()), 404, "PROVIDER_NOT_FOUND")
    error_of(api.send("PUT", "/v1/model-providers/bad", ADMIN, provider=PROVIDER | {"provider_kind": "nope"}),
             422, "INVALID_REQUEST")


def test_models_task_defaults_and_options(api):
    api.send("PUT", "/v1/model-providers/ext", ADMIN, provider=PROVIDER, credential=SECRET)
    model = {"provider_id": "ext", "model_type": "llm", "provider_model_name": "gpt", "display_name": "GPT"}
    created = api.send("PUT", "/v1/models/gpt", ADMIN, model=model)
    assert created.status_code == 200, created.text
    assert created.json()["model_version"] == 1 and "text_generation" in created.json()["capabilities"]
    assert api.send("PUT", "/v1/models/gpt", ADMIN, model=model | {"display_name": "GPT 2"}).json()[
        "display_name"] == "GPT 2"
    assert [item["model_id"] for item in api.client.get("/v1/models", headers=api.headers()).json()["models"]] == [
        "gpt"]
    defaults = api.send("PUT", "/v1/task-model-defaults", ADMIN,
                        defaults=[{"task_type": "answer_generation", "model_id": "gpt"}])
    assert defaults.status_code == 200, defaults.text
    assert defaults.json()[0]["model_id"] == "gpt" and defaults.json()[0]["updated_by"]["user_id"] == "admin"
    error_of(api.send("PUT", "/v1/task-model-defaults", ADMIN,
                      defaults=[{"task_type": "embedding", "model_id": "gpt"}]), 422, "MODEL_TYPE_MISMATCH")
    options = api.get("/v1/model-options?task_type=answer_generation", USER)
    assert options.status_code == 200
    assert options.json() == {"models": [{"model_id": "gpt", "display_name": "GPT 2", "model_type": "llm",
                                          "capabilities": options.json()["models"][0]["capabilities"]}],
                              "default_model_id": "gpt"}
    error_of(api.get("/v1/model-options?task_type=security_assessment", USER), 422, "INVALID_REQUEST")
    error_of(api.delete("/v1/models/gpt", ADMIN), 409, "MODEL_IN_USE")  # the task default refers to it
    validated = api.send("POST", "/v1/models/gpt/validate", ADMIN)
    assert validated.status_code == 200 and validated.json()["model"]["model_id"] == "gpt"


def test_model_settings_need_the_settings_access_check(api):
    error_of(api.client.get("/v1/models", headers={"Authorization": "Bearer token"}), 403, "SETTINGS_FORBIDDEN")
    api.client.cookies.clear()
    error_of(api.client.get("/v1/models", headers=api.headers()), 401, "AUTH_REQUIRED")
