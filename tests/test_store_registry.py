"""Contract 1.10 / 4.5 ModelRegistryStore, on memory and PostgreSQL."""
import pytest
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.contract.model_registry import (
    ModelAvailability,
    ModelCapability,
    ModelProvider,
    ModelType,
    RegisteredModel,
    TaskModelDefault,
)
from indexer.store.errors import StoreError

from tests.support.contract_suite import implementations
from tests.support.store_data import ADMIN, TS
from tests.support.stores import memory_stores, postgres_stores

stores = implementations(memory=memory_stores, postgres=postgres_stores)


def provider(**changes) -> ModelProvider:
    return ModelProvider.model_validate({
        "provider_id": "p1", "provider_kind": "openai_compatible", "display_name": "P1",
        "base_url": "https://llm.example/v1", "credential_ref": "vault:llm", "data_location": "external",
        "enabled": True, "connection_version": 0, "updated_at": TS} | changes)


def model(model_id="m1", **changes) -> RegisteredModel:
    return RegisteredModel.model_validate({
        "model_id": model_id, "model_version": 0, "provider_id": "p1", "model_type": "llm",
        "provider_model_name": "gpt", "display_name": "GPT", "settings": {"context_tokens": 8192},
        "capabilities": ["text_generation", "structured_output", "future_capability"], "enabled": True,
        "availability": {"state": "ready", "checked_at": None}, "settings_hash": "sha256:" + "0" * 64} | changes)


def test_1_10_provider_connection_version_and_credential_ref_only(stores):
    first = stores.registry.put_provider(provider(api_key="secret-value"))
    assert first.connection_version == 1 and first.credential_ref == "vault:llm"
    assert "secret-value" not in first.model_dump_json()
    assert stores.registry.put_provider(provider()) == first  # unchanged: no new version
    renamed = stores.registry.put_provider(provider(display_name="Renamed"))
    assert renamed.connection_version == 1 and renamed.display_name == "Renamed"
    moved = stores.registry.put_provider(provider(display_name="Renamed", base_url="https://llm2.example/v1"))
    assert moved.connection_version == 2
    old = stores.registry.get_provider("p1", connection_version=1)
    assert old.base_url == "https://llm.example/v1" and old.display_name == "Renamed"
    assert stores.registry.get_provider("p1") == moved and stores.registry.get_provider("nope") is None


def test_1_10_model_versions_are_kept(stores):
    stores.registry.put_provider(provider())
    first = stores.registry.put_model(model())
    assert first.model_version == 1 and first.capabilities == ["text_generation", "structured_output"]
    disabled = stores.registry.put_model(model(enabled=False))
    assert disabled.model_version == 1  # enabled is a current value, not a setting
    changed = stores.registry.put_model(model(enabled=False, settings={"context_tokens": 16384}))
    assert changed.model_version == 2
    assert stores.registry.get_model(ModelRef(model_id="m1", model_version=1)).settings == {"context_tokens": 8192}
    assert stores.registry.get_model("m1") == changed
    with pytest.raises(StoreError) as caught:
        stores.registry.put_model(model("m2", provider_id="unknown"))
    assert caught.value.code == "PROVIDER_NOT_FOUND"


def test_1_10_list_models_by_type_and_task(stores):
    stores.registry.put_provider(provider())
    stores.registry.put_model(model("m1"))
    stores.registry.put_model(model("m2", model_type="embedding", capabilities=["document_embedding"]))
    assert [item.model_id for item in stores.registry.list_models()] == ["m1", "m2"]
    assert [item.model_id for item in stores.registry.list_models(model_type=ModelType.EMBEDDING)] == ["m2"]
    assert [item.model_id for item in stores.registry.list_models(task_type=TaskType.SECURITY_ASSESSMENT)] == ["m1"]
    assert stores.registry.list_models(task_type=TaskType.EMBEDDING) == []  # query_embedding missing


def test_1_10_task_defaults_compare_and_swap(stores):
    stores.registry.put_provider(provider())
    stores.registry.put_model(model())
    default = TaskModelDefault(task_type=TaskType.ANSWER_GENERATION, model_id="m1", fallback_model_ids=[],
                               updated_by=ADMIN, updated_at=TS)
    saved = stores.registry.put_task_defaults(default, None)
    assert stores.registry.get_task_defaults() == [saved]
    with pytest.raises(StoreError) as caught:
        stores.registry.put_task_defaults(default, None)
    assert caught.value.code == "STATE_VERSION_MISMATCH"
    stores.clock.advance(seconds=1)
    assert stores.registry.put_task_defaults(default, saved.updated_at).updated_at == stores.clock.now()
    with pytest.raises(StoreError) as caught:
        stores.registry.put_task_defaults(default.model_copy(update={"fallback_model_ids": ["missing"]}),
                                          stores.clock.now())
    assert caught.value.code == "MODEL_NOT_FOUND"


def test_1_10_delete_refused_while_a_task_default_or_model_refers(stores):
    stores.registry.put_provider(provider())
    stores.registry.put_model(model("m1"))
    stores.registry.put_model(model("m2"))
    stores.registry.put_model(model("m2", settings={"context_tokens": 1}))  # two version rows
    default = TaskModelDefault(task_type=TaskType.ANSWER_GENERATION, model_id="m1", fallback_model_ids=["m2"],
                               updated_by=ADMIN, updated_at=TS)
    saved = stores.registry.put_task_defaults(default, None)
    for model_id in ("m1", "m2"):
        with pytest.raises(StoreError) as caught:
            stores.registry.delete_model(model_id)
        assert caught.value.code == "MODEL_IN_USE"
    with pytest.raises(StoreError) as caught:
        stores.registry.delete_provider("p1")
    assert caught.value.code == "MODEL_IN_USE"
    stores.clock.advance(seconds=1)
    stores.registry.put_task_defaults(default.model_copy(update={"fallback_model_ids": []}), saved.updated_at)
    stores.registry.delete_model("m2")
    assert stores.registry.get_model("m2") is None
    assert stores.registry.get_model(ModelRef(model_id="m2", model_version=1)) is None
    with pytest.raises(StoreError) as caught:
        stores.registry.delete_model("m2")
    assert caught.value.code == "MODEL_NOT_FOUND"
    stores.registry.put_provider(provider(provider_id="p2"))
    stores.registry.delete_provider("p2")
    assert stores.registry.get_provider("p2") is None
    with pytest.raises(StoreError) as caught:
        stores.registry.delete_provider("p2")
    assert caught.value.code == "PROVIDER_NOT_FOUND"


def test_1_10_validation_result_is_stored_only_on_what_it_read(stores):
    """R12: `record_validation` writes availability/capabilities by compare-and-swap, never other fields."""
    stores.registry.put_provider(provider())
    read = stores.registry.put_model(model())
    connection = stores.registry.get_provider("p1")
    checked = {"state": "ready", "checked_at": TS}
    stored = stores.registry.record_validation(read, connection, ModelAvailability.model_validate(checked),
                                               [ModelCapability.TEXT_GENERATION])
    assert stored.availability.checked_at == TS and stored.capabilities == ["text_generation"]
    assert stored.model_version == 2 and stores.registry.get_model("m1") == stored
    assert stores.registry.record_validation(read, connection, ModelAvailability.model_validate(checked)) is None
    stores.registry.put_model(stored.model_copy(update={"enabled": False}))
    assert stores.registry.record_validation(stored, connection, ModelAvailability.model_validate(checked)) is None
    assert stores.registry.get_model("m1").enabled is False
    disabled = stores.registry.get_model("m1")
    stores.registry.put_provider(provider(base_url="https://other.example/v1"))
    assert stores.registry.record_validation(disabled, connection, ModelAvailability.model_validate(checked)) is None
    stores.registry.delete_model("m1")
    assert stores.registry.record_validation(disabled, stores.registry.get_provider("p1"),
                                             ModelAvailability.model_validate(checked)) is None
    assert stores.registry.get_model("m1") is None


def test_1_10_connection_scoped_result_keeps_a_model_scoped_failure(stores):
    """R14-1: decided on the current row inside the locked update, not on what the caller read."""
    stores.registry.put_provider(provider())
    read = stores.registry.put_model(model())
    connection = stores.registry.get_provider("p1")
    failed = ModelAvailability.model_validate({"state": "misconfigured", "checked_at": TS, "error": {
        "code": "PROVIDER_VALIDATION_FAILED", "category": "invalid_request", "message": "bad settings",
        "retryable": False, "details": {"scope": "model"}}})
    assert stores.registry.record_validation(read, connection, failed) is not None
    ready = ModelAvailability.model_validate({"state": "ready", "checked_at": TS})
    assert stores.registry.record_validation(read, connection, ready, connection_scoped=True) is None
    assert stores.registry.get_model("m1").availability == failed
    disabled = ModelAvailability.model_validate({"state": "disabled", "checked_at": TS})
    assert stores.registry.record_validation(read, connection, disabled, connection_scoped=True).availability == disabled
    stores.registry.record_validation(read, connection, failed)
    assert stores.registry.record_validation(read, connection, ready).availability == ready  # model validation
