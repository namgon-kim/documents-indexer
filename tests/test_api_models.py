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


def test_configuration_is_one_snapshot_equal_to_the_separate_reads(api, world):
    """R06: the settings screen's connections, models and defaults come from one read of the store; read back
    through JSON (PostgreSQL) they equal what the separate list endpoints return."""
    api.send("PUT", "/v1/model-providers/ext", ADMIN, provider=PROVIDER, credential=SECRET)
    model = {"provider_id": "ext", "model_type": "llm", "provider_model_name": "gpt", "display_name": "GPT"}
    assert api.send("PUT", "/v1/models/gpt", ADMIN, model=model).status_code == 200
    assert api.send("PUT", "/v1/task-model-defaults", ADMIN, defaults=[
        {"task_type": "answer_generation", "model_id": "gpt", "fallback_model_ids": []}]).status_code == 200
    config = api.client.get("/v1/model-configuration", headers=api.headers()).json()
    assert config["providers"] == api.client.get("/v1/model-providers", headers=api.headers()).json()["providers"]
    assert config["models"] == api.client.get("/v1/models", headers=api.headers()).json()["models"]
    assert config["defaults"] == api.client.get("/v1/task-model-defaults", headers=api.headers()).json()
    db = world.stores.db
    store = MemoryModelRegistryStore(db) if hasattr(db, "tables") else PostgresModelRegistryStore(db)
    providers, models, defaults = store.read_configuration()
    assert (providers, models, defaults) == (store.list_providers(), store.list_models(), store.get_task_defaults())


def test_configuration_catalog_matches_adapters_and_wired_tasks(api):
    response = api.client.get("/v1/model-configuration", headers=api.headers())
    assert response.status_code == 200, response.text
    config = response.json()
    adapters = {item["provider_kind"]: item for item in config["adapters"]}
    assert set(adapters) == {"openai_compatible", "upstage", "paddle_vl", "cohere"}
    assert adapters["openai_compatible"]["validation_kind"] == "connection"
    assert adapters["upstage"]["requires_credential"]
    assert adapters["upstage"]["validation_kind"] == "configuration"
    models = {item["model_type"]: item for item in adapters["openai_compatible"]["model_types"]}
    assert set(models) == {"llm", "embedding", "vlm"}
    assert models["vlm"]["page_ocr"] == {"forced_ocr": False, "dpi_range": [50, 600]}
    fields = {item["key"]: item for item in models["embedding"]["settings"]}
    assert fields["dimension_count"] == {"key": "dimension_count", "required": True, "types": ["int"]}
    assert fields["document_model"]["required"]
    tasks = {item["task_type"]: item for item in config["tasks"]}
    assert {key for key, item in tasks.items() if item["active"]} == {
        "layout_analysis", "ocr", "embedding", "reranking", "agent_reasoning", "answer_generation",
        "security_assessment", "document_summarization", "image_review", "text_review",
    }
    # the page reader and the image reader are two model types of one adapter, each with its own declaration
    upstage = {item["model_type"]: item for item in adapters["upstage"]["model_types"]}
    assert set(upstage) == {"document_parser", "ocr"}
    assert upstage["document_parser"]["page_ocr"] == {"forced_ocr": True, "dpi_range": [50, 600]}
    assert "page_ocr" not in upstage["ocr"] and upstage["ocr"]["capabilities"] == ["text_recognition"]
    paddle = {item["model_type"]: item for item in adapters["paddle_vl"]["model_types"]}
    assert set(paddle) == {"document_parser"}
    assert paddle["document_parser"]["page_ocr"] == {"forced_ocr": False, "dpi_range": None}
    assert tasks["ocr"]["model_types"] == ["ocr", "vlm"] and tasks["layout_analysis"]["model_types"] == [
        "document_parser", "vlm"]
    assert not tasks["embedding"]["fallback_supported"]
    assert not tasks["query_rewrite"]["active"]
    assert set(api.get("/v1/model-options/catalog?purpose=upload", USER).json()) == {"layout_analysis", "ocr", "embedding"}
    assert set(api.get("/v1/model-options/catalog?purpose=question", USER).json()) == {
        "agent_reasoning", "answer_generation", "embedding", "reranking",
    }
    error_of(api.client.get("/v1/model-configuration", headers={"Authorization": "Bearer token"}),
             403, "SETTINGS_FORBIDDEN")


def test_create_only_preserves_existing_service_and_model(api):
    created = api.send("PUT", "/v1/model-providers/ext?create_only=true", ADMIN,
                       provider=PROVIDER, credential=SECRET)
    assert created.status_code == 200, created.text
    error_of(api.send("PUT", "/v1/model-providers/ext?create_only=true", ADMIN,
                      provider=PROVIDER | {"display_name": "overwrite"}, credential="new-secret"),
             409, "STATE_VERSION_MISMATCH")
    existing = api.client.get("/v1/model-providers/ext", headers=api.headers()).json()
    assert existing == created.json()
    model = {"provider_id": "ext", "model_type": "llm", "provider_model_name": "gpt", "display_name": "GPT"}
    saved = api.send("PUT", "/v1/models/gpt?create_only=true", ADMIN, model=model)
    assert saved.status_code == 200, saved.text
    error_of(api.send("PUT", "/v1/models/gpt?create_only=true", ADMIN, model=model | {"display_name": "overwrite"}),
             409, "STATE_VERSION_MISMATCH")
    assert api.client.get("/v1/models/gpt", headers=api.headers()).json() == saved.json()
    config = api.client.get("/v1/model-configuration", headers=api.headers())
    assert config.json()["models"][0]["model_id"] == "gpt"
    assert SECRET not in config.text and "new-secret" not in config.text


def test_task_default_revision_checked_on_save_and_clear(api):
    api.send("PUT", "/v1/model-providers/ext", ADMIN, provider=PROVIDER, credential=SECRET)
    model = {"provider_id": "ext", "model_type": "llm", "provider_model_name": "gpt", "display_name": "GPT"}
    assert api.send("PUT", "/v1/models/gpt", ADMIN, model=model).status_code == 200
    assert api.send("PUT", "/v1/models/other", ADMIN, model=model | {"display_name": "Other"}).status_code == 200
    entry = {"task_type": "answer_generation", "model_id": "gpt", "expected_updated_at": None}
    created = api.send("PUT", "/v1/task-model-defaults", ADMIN, defaults=[entry])
    assert created.status_code == 200, created.text
    first_revision = created.json()[0]["updated_at"]
    error_of(api.send("PUT", "/v1/task-model-defaults", ADMIN, defaults=[entry]), 409, "STATE_VERSION_MISMATCH")
    changed = api.send("PUT", "/v1/task-model-defaults", ADMIN,
                       defaults=[entry | {"model_id": "other", "expected_updated_at": first_revision}])
    assert changed.status_code == 200, changed.text
    revision = changed.json()[0]["updated_at"]
    assert revision != first_revision
    path = "/v1/task-model-defaults/answer_generation"
    stale = api.client.delete(path, headers=api.headers(ADMIN), params={"expected_updated_at": first_revision})
    error_of(stale, 409, "STATE_VERSION_MISMATCH")
    assert api.get("/v1/model-options/catalog?purpose=question", USER).json()["answer_generation"][
        "default_model_id"] == "other"
    cleared = api.client.delete(path, headers=api.headers(ADMIN), params={"expected_updated_at": revision})
    assert cleared.status_code == 204, cleared.text
    assert api.client.get("/v1/task-model-defaults", headers=api.headers()).json() == []
    assert api.get("/v1/model-options/catalog?purpose=question", USER).json()["answer_generation"][
        "default_model_id"] is None


def test_service_and_model_edits_use_the_revision_read_by_the_operator(api):
    first = api.send("PUT", "/v1/model-providers/ext", ADMIN, provider=PROVIDER, credential=SECRET)
    assert first.status_code == 200, first.text
    first_revision = first.json()["updated_at"]
    changed = api.send("PUT", "/v1/model-providers/ext", ADMIN, provider=PROVIDER | {"display_name": "New service"})
    assert changed.status_code == 200, changed.text
    stale = "/v1/model-providers/ext?expected_updated_at=" + first_revision.replace("+", "%2B")
    error_of(api.send("PUT", stale, ADMIN, provider=PROVIDER), 409, "STATE_VERSION_MISMATCH")
    disabled = api.send("PUT", "/v1/model-providers/ext/enabled", ADMIN, enabled=False)
    assert disabled.status_code == 200 and not disabled.json()["enabled"]
    assert disabled.json()["display_name"] == "New service"
    assert disabled.json()["credential_ref"] == first.json()["credential_ref"]
    assert api.send("PUT", "/v1/model-providers/ext/enabled", ADMIN, enabled=True).status_code == 200

    model = {"provider_id": "ext", "model_type": "llm", "provider_model_name": "gpt", "display_name": "GPT"}
    created = api.send("PUT", "/v1/models/gpt", ADMIN, model=model)
    assert created.status_code == 200, created.text
    updated = api.send("PUT", "/v1/models/gpt", ADMIN, model=model | {"display_name": "New model"})
    assert updated.status_code == 200, updated.text
    version = created.json()["model_version"]
    error_of(api.send("PUT", f"/v1/models/gpt?expected_model_version={version}&expected_enabled=true", ADMIN,
                      model=model), 409, "STATE_VERSION_MISMATCH")
    version = updated.json()["model_version"]
    disabled_model = api.send("PUT", "/v1/models/gpt/enabled", ADMIN, enabled=False)
    assert disabled_model.status_code == 200 and not disabled_model.json()["enabled"]
    assert disabled_model.json()["display_name"] == "New model"
    error_of(api.send("PUT", f"/v1/models/gpt?expected_model_version={version}&expected_enabled=true", ADMIN,
                      model=model), 409, "STATE_VERSION_MISMATCH")
    assert api.delete("/v1/models/gpt", ADMIN).status_code == 204
    error_of(api.send("PUT", f"/v1/models/gpt?expected_model_version={version}&expected_enabled=false", ADMIN,
                      model=model), 409, "STATE_VERSION_MISMATCH")
    revision = api.client.get("/v1/model-providers/ext", headers=api.headers()).json()["updated_at"]
    assert api.delete("/v1/model-providers/ext", ADMIN).status_code == 204
    path = "/v1/model-providers/ext?expected_updated_at=" + revision.replace("+", "%2B")
    error_of(api.send("PUT", path, ADMIN, provider=PROVIDER), 409, "STATE_VERSION_MISMATCH")
