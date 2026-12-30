"""Contract 1.10 model registration service (plan F-06 model_registry) and the secret provider."""
import json
import logging
from dataclasses import replace

import httpx
import pytest
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.contract.model_registry import ModelType
from indexer.model_registry.errors import ModelError
from indexer.model_registry.secrets import (
    EnvironmentSecretProvider,
    MountedFileSecretProvider,
    Secret,
    SecretUnavailable,
)
from indexer.model_registry.service import ModelRegistryService, NoExternalReferences

from tests.support.contract_suite import implementations
from tests.support.models import SECRET, make_world, model, provider, put_task_default
from tests.support.store_data import ADMIN
from tests.support.stores import memory_stores, postgres_stores


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


def test_1_10_secret_values_never_print(tmp_path):
    secret = Secret(SECRET)
    assert SECRET not in repr(secret) and SECRET not in str(secret) and SECRET not in f"{secret}"
    with pytest.raises(TypeError):
        import pickle
        pickle.dumps(secret)
    files = MountedFileSecretProvider(tmp_path)
    reference = files.store("provider-x", SECRET)
    assert reference.startswith("file:provider-x-") and files.resolve(reference) == Secret(SECRET)
    assert (tmp_path / reference.removeprefix("file:")).stat().st_mode & 0o777 == 0o600
    assert files.store("provider-x", SECRET) != reference  # every stored value gets its own reference
    files.discard(reference)
    with pytest.raises(SecretUnavailable):
        files.resolve(reference)
    with pytest.raises(SecretUnavailable) as caught:
        files.resolve("file:missing")
    assert "file:missing" in str(caught.value)
    with pytest.raises(SecretUnavailable):
        files.resolve("file:../escape")
    env = EnvironmentSecretProvider({"LLM_KEY": SECRET})
    assert env.resolve("env:LLM_KEY").reveal() == SECRET
    with pytest.raises(SecretUnavailable) as caught:
        env.resolve("env:OTHER")
    assert SECRET not in str(caught.value)


def test_1_10_credential_is_write_only_and_kept_when_omitted(world, caplog):
    caplog.set_level(logging.DEBUG)
    stored = world.service.put_provider(provider("ext"), credential=SECRET)
    assert stored.credential_ref.startswith("file:provider-ext-") and stored.connection_version == 1
    for text in (repr(stored), stored.model_dump_json(), json.dumps(stored.to_contract(), default=str), caplog.text):
        assert SECRET not in text
    kept = world.service.put_provider(provider("ext", display_name="Renamed"))
    assert kept.credential_ref == stored.credential_ref and kept.connection_version == 1
    moved = world.service.put_provider(provider("ext", base_url="https://other.example/v1"))
    assert moved.connection_version == 2
    with pytest.raises(ModelError) as caught:
        world.service.put_provider(provider("bad", provider_kind="unknown"))
    assert caught.value.code == "INVALID_REQUEST"


def test_1_10_model_settings_capabilities_and_versions(world):
    world.service.put_provider(provider("ext"))
    first = world.service.put_model(model("m1", settings={"context_tokens": 8192}))
    assert first.model_version == 1 and set(first.capabilities) == {"text_generation", "structured_output"}
    assert first.settings_hash.startswith("sha256:") and first.availability.state == "ready"
    assert first.availability.checked_at is None  # not validated yet
    same = world.service.put_model(model("m1", settings={"context_tokens": 8192}))
    assert same.model_version == 1
    changed = world.service.put_model(model("m1", settings={"context_tokens": 16384}))
    assert changed.model_version == 2 and changed.settings_hash != first.settings_hash
    assert world.service.get_model(ModelRef(model_id="m1", model_version=1)).settings == {"context_tokens": 8192}
    with pytest.raises(ModelError) as caught:
        world.service.put_model(model("m2", settings={"api_key": "x"}))
    assert caught.value.code == "INVALID_REQUEST" and caught.value.error.details["keys"] == "api_key"
    with pytest.raises(ModelError) as caught:
        world.service.put_model(model("m3", model_type="reranker"))
    assert caught.value.code == "MODEL_TYPE_MISMATCH"
    with pytest.raises(ModelError) as caught:
        world.service.put_model(model("m4", capabilities=["reranking"]))
    assert caught.value.code == "INVALID_REQUEST"
    with pytest.raises(ModelError) as caught:
        world.service.put_model(model("m5", provider_id="nope"))
    assert caught.value.code == "PROVIDER_NOT_FOUND"


def test_1_10_enable_disable_and_provider_disable_set_availability(world):
    world.service.put_provider(provider("ext"))
    world.service.put_model(model("m1"))
    assert world.service.set_model_enabled("m1", False).availability.state == "disabled"
    assert world.service.set_model_enabled("m1", True).availability.state == "ready"
    world.service.set_provider_enabled("ext", False)
    assert world.service.get_model("m1").availability.state == "disabled"
    assert world.service.options(TaskType.ANSWER_GENERATION) == []
    world.service.set_provider_enabled("ext", True)
    assert world.service.get_model("m1").availability.state == "ready"
    assert [item.model_id for item in world.service.options(TaskType.ANSWER_GENERATION)] == ["m1"]
    world.service.put_provider(provider("cohere", provider_kind="cohere"))  # requires a credential
    world.service.put_model(model("r1", provider_id="cohere", model_type="reranker"))
    assert world.service.get_model("r1").availability.state == "misconfigured"


def test_1_10_validation_sets_availability_without_exposing_credentials(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.service.put_provider(provider("ext"), credential=SECRET)
    world.service.put_model(model("m1"))
    world.http.responses["/models"] = [(200, {"data": []})]
    outcome = world.service.validate_provider("ext")
    assert outcome.ok
    assert world.http.requests[-1].headers["authorization"] == f"Bearer {SECRET}"
    checked = world.service.get_model("m1")
    assert checked.availability.state == "ready" and checked.availability.checked_at == world.clock.now()
    world.http.responses["/models"] = [(401, {"error": "bad key"})]
    outcome = world.service.validate_model("m1")
    assert not outcome.ok and outcome.error.code == "PROVIDER_VALIDATION_FAILED"
    failed = world.service.get_model("m1")
    assert failed.availability.state == "misconfigured" and failed.availability.error.code == "PROVIDER_VALIDATION_FAILED"
    (world.secrets_dir / world.service.provider("ext").credential_ref.removeprefix("file:")).unlink()
    outcome = world.service.validate_provider("ext")
    assert not outcome.ok and outcome.error.code == "PROVIDER_VALIDATION_FAILED"
    for text in (outcome.error.model_dump_json(), failed.model_dump_json(), caplog.text):
        assert SECRET not in text


def test_1_10_task_default_requires_matching_type(world):
    world.service.put_provider(provider("ext"))
    world.service.put_model(model("m1"))
    world.service.put_model(model("e1", model_type="embedding"))
    with pytest.raises(ModelError) as caught:
        put_task_default(world.service, TaskType.ANSWER_GENERATION, "e1", [], ADMIN, None)
    assert caught.value.code == "MODEL_TYPE_MISMATCH"
    with pytest.raises(ModelError) as caught:
        put_task_default(world.service, TaskType.ANSWER_GENERATION, "missing", [], ADMIN, None)
    assert caught.value.code == "MODEL_NOT_FOUND"
    with pytest.raises(ModelError) as caught:
        put_task_default(world.service, TaskType.ANSWER_GENERATION, "m1", ["m1"], ADMIN, None)
    assert caught.value.code == "INVALID_REQUEST"
    default = put_task_default(world.service, TaskType.ANSWER_GENERATION, "m1", [], ADMIN, None)
    assert world.service.task_default(TaskType.ANSWER_GENERATION) == default


def test_1_10_embedding_takes_no_fallback_models(world):
    world.service.put_provider(provider("ext"))
    world.service.put_model(model("e1", model_type="embedding"))
    world.service.put_model(model("e2", model_type="embedding"))
    for save in (lambda: put_task_default(world.service, TaskType.EMBEDDING, "e1", ["e2"], ADMIN, None),
                 lambda: world.service.put_task_defaults([(TaskType.EMBEDDING, "e1", ["e2"])], ADMIN)):
        with pytest.raises(ModelError) as caught:
            save()
        assert caught.value.code == "INVALID_REQUEST"
    assert world.service.task_default(TaskType.EMBEDDING) is None


def test_1_10_connection_change_must_keep_serving_its_models(stores, world):
    service = _service_on(stores, world)
    before = service.put_provider(provider("ext"), credential=SECRET)
    models = [service.put_model(model("m1")), service.put_model(model("e1", model_type="embedding"))]
    files = sorted(world.secrets_dir.rglob("*"))
    with pytest.raises(ModelError) as caught:
        service.put_provider(provider("ext", provider_kind="cohere"), credential="another-secret")
    assert caught.value.code == "MODEL_TYPE_MISMATCH"
    assert caught.value.error.details["model_ids"] == "e1, m1" and "e1, m1" in caught.value.error.message
    assert service.provider("ext") == before
    assert service.store.list_models() == sorted(models, key=lambda item: item.model_id)
    assert sorted(world.secrets_dir.rglob("*")) == files  # the new credential is discarded again


def test_1_10_provider_kind_can_change_when_the_new_adapter_serves_the_models(stores, world):
    service = _service_on(stores, world)
    service.put_provider(provider("ext", provider_kind="upstage"), credential=SECRET)
    # narrowed, so that keeping the old list and declaring again differ
    service.put_model(model("p1", model_type="document_parser", capabilities=["layout_analysis"]))
    assert [item.value for item in service.store.get_model("p1").capabilities] == ["layout_analysis"]
    assert service.put_provider(provider("ext", provider_kind="paddle_vl")).provider_kind == "paddle_vl"
    assert [item.value for item in service.store.get_model("p1").capabilities] == sorted(
        item.value for item in service.catalog.spec("paddle_vl").capabilities[ModelType.DOCUMENT_PARSER])


class _NoParserSettings:
    """The real adapters, except that `paddle_vl` accepts no parser settings (today both parsers accept the same)."""

    def __init__(self, adapters):
        self.adapters = adapters

    def spec(self, provider_kind):
        spec = self.adapters.spec(provider_kind)
        return replace(spec, settings={}) if provider_kind == "paddle_vl" else spec


def test_1_10_connection_change_must_accept_its_models_settings(stores, world):
    service = _service_on(stores, world)
    service.catalog = _NoParserSettings(world.adapters)
    before = service.put_provider(provider("ext", provider_kind="upstage"), credential=SECRET)
    stored = service.put_model(model("p1", model_type="document_parser", settings={"mode": "enhanced"}))
    with pytest.raises(ModelError) as caught:
        service.put_provider(provider("ext", provider_kind="paddle_vl"))
    assert caught.value.code == "INVALID_REQUEST" and caught.value.error.details["model_ids"] == "p1"
    assert service.provider("ext") == before and service.store.get_model("p1") == stored


class Referenced(NoExternalReferences):
    def model_references(self, model_id):
        return ["processing_history"] if model_id == "m2" else []


def test_1_10_delete_refused_while_referenced(world):
    world.service.references = Referenced()
    world.service.put_provider(provider("ext"))
    world.service.put_model(model("m1"))
    world.service.put_model(model("m2"))
    world.service.put_model(model("m3"))
    put_task_default(world.service, TaskType.ANSWER_GENERATION, "m3", ["m1"], ADMIN, None)
    for model_id, reference in (("m1", "task_default"), ("m3", "task_default"), ("m2", "processing_history")):
        with pytest.raises(ModelError) as caught:
            world.service.delete_model(model_id)
        assert caught.value.code == "MODEL_IN_USE" and caught.value.error.category == "conflict"
        assert caught.value.error.details["reference"] == reference
    with pytest.raises(ModelError) as caught:
        world.service.delete_provider("ext")
    assert caught.value.code == "MODEL_IN_USE"
    world.service.put_provider(provider("spare"))
    world.service.put_model(model("s1", provider_id="spare"))
    world.service.delete_model("s1")
    assert world.service.store.get_model("s1") is None
    assert world.service.store.get_model(ModelRef(model_id="s1", model_version=1)) is None
    world.service.delete_provider("spare")
    assert world.service.store.get_provider("spare") is None
    with pytest.raises(ModelError) as caught:
        world.service.delete_model("s1")
    assert caught.value.code == "MODEL_NOT_FOUND"


# Review fixes R12, R14 ------------------------------------------------------------------------------------

stores = implementations(memory=memory_stores, postgres=postgres_stores)


def _service_on(stores, world) -> ModelRegistryService:
    return ModelRegistryService(stores.registry, world.adapters, world.service.secrets,
                                secret_writer=world.service.secret_writer, clock=world.clock.now)


@pytest.mark.parametrize("change", ["disable", "delete", "settings", "provider_disable"])
def test_1_10_validation_does_not_overwrite_a_concurrent_change(stores, world, change):
    """R12: a validation result is stored only on the model and connection it checked."""
    service = _service_on(stores, world)
    service.put_provider(provider("ext"), credential=SECRET)
    service.put_model(model("m1"))

    def handler(request):
        if change == "disable":
            service.set_model_enabled("m1", False)
        elif change == "delete":
            service.delete_model("m1")
        elif change == "settings":
            service.put_model(model("m1", provider_model_name="m1-new"))
        else:
            service.set_provider_enabled("ext", False)
        return httpx.Response(200, json={"data": []})
    world.adapters.client = httpx.Client(transport=httpx.MockTransport(handler))
    assert service.validate_model("m1").ok
    current = stores.registry.get_model("m1")
    if change == "delete":
        assert current is None
    elif change == "settings":
        assert current.model_version == 2 and current.availability.checked_at is None
    else:
        assert current.availability.state == "disabled" and current.availability.checked_at is None
        assert current.enabled is (change != "disable")


def test_1_10_provider_validation_keeps_a_models_own_misconfiguration(stores, world):
    """R14: the connection check neither clears nor sets a model's own settings failure."""
    service = _service_on(stores, world)
    service.put_provider(provider("ext"), credential=SECRET)
    service.put_model(model("good"))
    service.put_model(model("bad", model_type="embedding", settings={
        "document_model": "doc", "query_model": "query", "dimension_count": 0, "max_input_bytes": 3800,
        "batch_size": 8}))
    world.http.responses["/models"] = [(200, {"data": []})]
    outcome = service.validate_model("bad")
    assert not outcome.ok and outcome.error.details["scope"] == "model"
    assert service.validate_provider("ext").ok
    bad, good = stores.registry.get_model("bad"), stores.registry.get_model("good")
    assert bad.availability.state == "misconfigured" and bad.availability.error.details["scope"] == "model"
    assert good.availability.state == "ready" and good.availability.checked_at == world.clock.now()
    world.http.responses["/models"] = [(401, {})]
    assert not service.validate_provider("ext").ok  # a connection failure is recorded on the others only
    assert stores.registry.get_model("bad").availability == bad.availability
    assert stores.registry.get_model("good").availability.state == "misconfigured"
    world.http.responses["/models"] = [(200, {"data": []})]
    assert service.validate_provider("ext").ok
    assert stores.registry.get_model("good").availability.state == "ready"
    service.put_model(model("bad", model_type="embedding", settings={
        "document_model": "doc", "query_model": "query", "dimension_count": 3, "max_input_bytes": 3800,
        "batch_size": 8}))
    assert service.validate_model("bad").ok  # only the model's own validation clears it
    assert stores.registry.get_model("bad").availability.state == "ready"


# Follow-up review fixes R07-1, R12-1, R14-1 ------------------------------------------------------------------

EMBEDDING = {"document_model": "doc", "query_model": "query", "dimension_count": 3}


@pytest.mark.parametrize("settings, message, keys", [
    ({"document_model": "doc", "query_model": "query"}, "requires", "dimension_count"),
    ({}, "requires", "dimension_count,document_model,query_model"),
    (EMBEDDING | {"dimension_count": "3"}, "type", "dimension_count"),
    (EMBEDDING | {"dimension_count": True}, "type", "dimension_count"),
    (EMBEDDING | {"document_model": 1, "batch_size": 8.5}, "type", "batch_size,document_model"),
])
def test_1_10_registration_checks_required_settings_and_types(world, settings, message, keys):
    """R07-1: the adapter's declared required keys and value types are checked when the model is registered."""
    world.service.put_provider(provider("ext"))
    with pytest.raises(ModelError) as caught:
        world.service.put_model(model("e1", model_type="embedding", settings=settings))
    assert caught.value.code == "INVALID_REQUEST" and message in caught.value.error.message
    assert caught.value.error.details["keys"] == keys and world.service.store.get_model("e1") is None
    with pytest.raises(ModelError) as caught:
        world.service.put_model(model("l1", settings={"context_tokens": "8192"}))
    assert caught.value.code == "INVALID_REQUEST" and caught.value.error.details["keys"] == "context_tokens"
    assert world.service.put_model(model("e1", model_type="embedding", settings=EMBEDDING)).model_version == 1


class _ChangeAfterRead:
    """Runs `change` right after the service reads the model list, before it writes anything back."""

    def __init__(self, store, change):
        self.store, self.change = store, change

    def __getattr__(self, name):
        return getattr(self.store, name)

    def list_models(self, *args, **kwargs):
        models = self.store.list_models(*args, **kwargs)
        change, self.change = self.change, None
        if change:
            change()
        return models


def test_1_10_connection_change_writes_availability_only_on_what_it_read(stores, world):
    """R12-1: a connection change does not re-save a model it read before a concurrent settings change."""
    direct = _service_on(stores, world)
    direct.put_provider(provider("ext"))
    direct.put_model(model("m1"))
    direct.put_model(model("m2"))
    service = ModelRegistryService(_ChangeAfterRead(stores.registry, lambda: direct.put_model(
        model("m1", provider_model_name="m1-new"))), world.adapters, world.service.secrets, clock=world.clock.now)
    service.set_provider_enabled("ext", False)
    changed, other = stores.registry.get_model("m1"), stores.registry.get_model("m2")
    assert changed.model_version == 2 and changed.provider_model_name == "m1-new"  # not reverted
    assert changed.availability.state == "disabled"  # the concurrent change computed it itself
    assert other.model_version == 1 and other.availability.state == "disabled"  # availability only


def test_1_10_model_validation_during_a_connection_check_is_kept(stores, world):
    """R14-1: a model's own failure recorded after the connection check read the models stays."""
    service = _service_on(stores, world)
    service.put_provider(provider("ext"), credential=SECRET)
    service.put_model(model("good"))
    service.put_model(model("bad", model_type="embedding", settings=EMBEDDING | {"dimension_count": 0}))
    validated = []

    def handler(request):
        if not validated:  # the connection check is in flight: the model check finishes first
            validated.append(service.validate_model("bad"))
        return httpx.Response(200, json={"data": []})
    world.adapters.client = httpx.Client(transport=httpx.MockTransport(handler))
    assert service.validate_provider("ext").ok and not validated[0].ok
    bad = stores.registry.get_model("bad")
    assert bad.availability.state == "misconfigured" and bad.availability.error.details["scope"] == "model"
    assert stores.registry.get_model("good").availability.state == "ready"


# --- API review R14–R16 ------------------------------------------------------------------------------------------


def test_task_defaults_are_written_all_or_none(world):  # R14
    world.service.put_provider(provider("ext"))
    world.service.put_model(model("m1"))
    world.service.put_model(model("e1", model_type="embedding"))
    with pytest.raises(ModelError) as caught:
        world.service.put_task_defaults([(TaskType.ANSWER_GENERATION, "m1", []),
                                         (TaskType.AGENT_REASONING, "m1", []),
                                         (TaskType.EMBEDDING, "m1", [])], ADMIN)  # the last one does not fit
    assert caught.value.code == "MODEL_TYPE_MISMATCH"
    assert world.service.store.get_task_defaults() == []  # none of the earlier items was kept
    stored = world.service.put_task_defaults([(TaskType.ANSWER_GENERATION, "m1", []),
                                              (TaskType.EMBEDDING, "e1", [])], ADMIN)
    assert {item.task_type for item in stored} == {TaskType.ANSWER_GENERATION, TaskType.EMBEDDING}


def test_a_name_change_keeps_the_validated_capabilities(world):  # R15
    from indexer.model_registry.service import availability
    stored_provider = world.service.put_provider(provider("ext"))
    first = world.service.put_model(model("m1"))
    assert set(first.capabilities) == {"text_generation", "structured_output"}
    # A validation confirmed only text generation.
    world.service.store.record_validation(first, stored_provider, availability("ready", world.clock.now()),
                                          ["text_generation"])
    renamed = world.service.put_model(model("m1", display_name="새 이름"))  # capabilities not sent
    assert renamed.capabilities == ["text_generation"]
    asked = world.service.put_model(model("m1", display_name="또 다른 이름",
                                          capabilities=["text_generation", "structured_output"]))
    assert asked.capabilities == ["text_generation"]  # same conditions: never widened without a validation
    changed = world.service.put_model(model("m1", settings={"context_tokens": 4096}))
    assert set(changed.capabilities) == {"text_generation", "structured_output"}  # new conditions: check again
    assert changed.availability.checked_at is None


@pytest.mark.parametrize("change", ["address", "credential"])
def test_a_connection_or_credential_change_voids_earlier_validations(world, change):  # R16
    world.service.put_provider(provider("ext"), credential=SECRET)
    world.service.put_model(model("m1"))
    world.http.responses["/models"] = [(200, {"data": []})]
    assert world.service.validate_provider("ext").ok
    assert world.service.get_model("m1").availability.checked_at is not None
    if change == "address":
        world.service.put_provider(provider("ext", base_url="https://other.example/v1"))
    else:  # a replaced credential is a new reference and a new connection version (R20, R20-1)
        before = world.service.provider("ext").credential_ref
        stored = world.service.put_provider(provider("ext"), credential="another-secret-value")
        assert stored.credential_ref != before and stored.connection_version == 2
    refreshed = world.service.get_model("m1").availability
    assert refreshed.state == "ready" and refreshed.checked_at is None  # not the validated connection any more


def test_a_new_connection_clears_an_old_validation_failure(world):  # R16-1
    world.service.put_provider(provider("ext"), credential=SECRET)
    world.service.put_model(model("m1"))
    world.http.responses["/models"] = [(401, {"error": "bad key"})]
    assert not world.service.validate_model("m1").ok
    assert world.service.get_model("m1").availability.state == "misconfigured"
    world.service.put_provider(provider("ext"), credential="a-correct-secret-value")
    fixed = world.service.get_model("m1").availability
    assert fixed.state == "ready" and fixed.checked_at is None  # the old failure is no input of the new state


def test_a_connection_change_records_the_hash_the_model_runs_with(world):  # R19
    world.service.put_provider(provider("ext"))
    first = world.service.put_model(model("m1"))
    world.service.put_provider(provider("ext", base_url="https://other.example/v1"))
    moved = world.service.get_model("m1")
    assert moved.settings_hash != first.settings_hash and moved.model_version == first.model_version + 1
    assert world.service.get_model(ModelRef(model_id="m1", model_version=first.model_version)).settings_hash \
        == first.settings_hash  # the earlier version keeps the hash it ran with


def test_a_late_validation_of_a_replaced_credential_is_discarded(world):  # R20
    from indexer.model_registry.service import availability
    old_connection = world.service.put_provider(provider("ext"), credential=SECRET)
    read = world.service.put_model(model("m1"))
    world.service.put_provider(provider("ext"), credential="a-replaced-secret-value")
    late = world.service.store.record_validation(read, old_connection, availability("ready", world.clock.now()))
    assert late is None and world.service.get_model("m1").availability.checked_at is None


# --- API review round 3 ------------------------------------------------------------------------------------------


def test_a_validation_holds_only_for_the_type_and_provider_it_checked(world):  # R16-2
    from indexer.model_registry.service import availability
    connection = world.service.put_provider(provider("ext"))
    world.service.put_provider(provider("twin", base_url=connection.base_url))  # same kind and address: same hash
    checked = world.service.put_model(model("m1"))
    world.service.store.record_validation(checked, connection, availability("ready", world.clock.now()))
    moved = world.service.put_model(model("m1", provider_id="twin"))
    assert moved.settings_hash == checked.settings_hash  # the hash alone cannot tell the providers apart
    assert moved.availability.checked_at is None  # not the provider the validation checked


def test_a_connection_and_its_models_change_together(world, monkeypatch):  # R19-1
    world.service.put_provider(provider("ext"), credential=SECRET)
    world.service.put_model(model("m1"))
    before = world.service.provider("ext")

    def broken(*args, **kwargs):
        raise RuntimeError("stopped between the connection and its models")
    monkeypatch.setattr(world.service.store, "record_validation", broken)
    with pytest.raises(RuntimeError):
        world.service.put_provider(provider("ext", base_url="https://other.example/v1"), credential="new-secret-v")
    assert world.service.provider("ext") == before  # nothing of the change stays
    assert sorted(path.name for path in world.secrets_dir.iterdir() if not path.name.startswith(".")) == [
        before.credential_ref.removeprefix("file:")]  # the new credential was discarded again


def test_a_model_changed_during_a_connection_change_is_reconciled(world, monkeypatch):  # R19-1
    world.service.put_provider(provider("ext"))
    world.service.put_model(model("m1"))
    store, calls = world.service.store, []
    original = store.record_validation

    def concurrent_edit(read, *args, **kwargs):
        calls.append(read.model_version)
        if len(calls) == 1:  # another writer changes the model first: this compare-and-swap fails
            store.put_model(read.model_copy(update={"display_name": "다른 이름", "model_version": None}))
        return original(read, *args, **kwargs)
    monkeypatch.setattr(store, "record_validation", concurrent_edit)
    moved = world.service.put_provider(provider("ext", base_url="https://other.example/v1"))
    current = world.service.get_model("m1")
    assert len(calls) == 2 and current.display_name == "다른 이름"
    from indexer.model_registry.service import settings_hash
    assert current.settings_hash == settings_hash(moved, current.provider_model_name, dict(current.settings))


def test_a_replaced_credential_is_not_used_by_older_connection_versions(world):  # R20-1
    from indexer.model_registry.secrets import SecretUnavailable
    first = world.service.put_provider(provider("ext"), credential=SECRET)
    second = world.service.put_provider(provider("ext"), credential="a-new-secret-value")
    assert second.credential_ref != first.credential_ref and second.connection_version == 2
    old = world.service.store.get_provider("ext", 1)
    assert old.credential_ref == first.credential_ref
    with pytest.raises(SecretUnavailable):  # a call pinned to v1 fails, never runs with the new credential
        world.service.credential(old)
    assert world.service.credential(second).reveal() == "a-new-secret-value"


def test_a_new_connection_resets_the_confirmed_capabilities(world):  # R21-1
    from indexer.model_registry.service import availability
    connection = world.service.put_provider(provider("ext"))
    checked = world.service.put_model(model("m1"))
    world.service.store.record_validation(checked, connection, availability("ready", world.clock.now()),
                                          ["text_generation"])
    assert world.service.get_model("m1").capabilities == ["text_generation"]
    world.service.put_provider(provider("ext", base_url="https://other.example/v1"))
    moved = world.service.get_model("m1")
    assert set(moved.capabilities) == {"text_generation", "structured_output"}  # the new adapter's declaration
    assert moved.availability.checked_at is None  # to be validated on the new connection


# --- API review round 4: races between real transactions (two connections on PostgreSQL) -----------------------


def _race(stores, first, second, hook_target, hook_names, at=1):
    """Run `first` and `second` in two threads (two connections on PostgreSQL). `first` pauses right after its
    `at`-th call of one of `hook_names` on `hook_target`, until `second` waits for a lock or has ended. Returns their
    results or errors."""
    import threading

    from tests.support.races import lock_watch
    started, results = threading.Event(), {}
    owner, calls = {}, []

    def wrap(name):
        original = getattr(hook_target, name)

        def hooked(*args, **kwargs):
            value = original(*args, **kwargs)
            if threading.current_thread().name == "first" and not started.is_set():
                calls.append(name)
                if len(calls) < at:
                    return value
                started.set()
                waited_for(threads[1])  # `first` keeps whatever it holds now
            return value
        owner[name] = original
        setattr(hook_target, name, hooked)

    for name in hook_names:
        if hasattr(hook_target, name):
            wrap(name)

    def run(name, action):
        if name == "second":
            started.wait(5)
        try:
            results[name] = action()
        except Exception as error:  # noqa: BLE001 - the race outcome is what the test checks
            results[name] = error
    threads = [threading.Thread(target=run, args=("first", first), name="first"),
               threading.Thread(target=run, args=("second", second), name="second")]
    with lock_watch(stores.db) as waited_for:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(40)
    for name, original in owner.items():
        setattr(hook_target, name, original)
    # Both threads must have ended and recorded a result: a thread still waiting (a lock cycle the database did
    # not break) or one that never ran is a failure, never an empty pass.
    assert not any(thread.is_alive() for thread in threads), "a thread did not finish"
    assert set(results) == {"first", "second"}, results
    assert started.is_set(), "the first thread never reached the pause"
    return results


def test_a_validation_and_a_connection_change_do_not_deadlock(stores, world):  # R25
    from indexer.model_registry.service import availability
    service = _service_on(stores, world)
    connection = service.put_provider(provider("ext"))
    read = service.put_model(model("m1"))
    results = _race(stores, lambda: service.put_provider(provider("ext", base_url="https://other.example/v1")),
                    lambda: stores.registry.record_validation(read, connection,
                                                              availability("ready", world.clock.now())),
                    stores.registry, ["put_provider"])
    assert not any(isinstance(value, Exception) for value in results.values()), results
    assert results["second"] is None  # the late result of the old connection is discarded, not deadlocked
    assert service.get_model("m1").availability.checked_at is None


def test_a_model_written_during_a_connection_change_runs_with_its_hash(stores, world):  # R19-2
    from indexer.model_registry.service import settings_hash
    service = _service_on(stores, world)
    service.put_provider(provider("ext"))
    results = _race(stores, lambda: service.put_model(model("m1")),
                    lambda: service.put_provider(provider("ext", base_url="https://other.example/v1")),
                    stores.registry, ["lock_provider", "get_provider"])
    assert not any(isinstance(value, Exception) for value in results.values()), results
    stored, connection = service.get_model("m1"), service.provider("ext")
    assert stored.settings_hash == settings_hash(connection, stored.provider_model_name, dict(stored.settings))


def test_a_concurrent_edit_never_restores_a_replaced_credential(stores, world):  # R20-2
    service = _service_on(stores, world)
    service.put_provider(provider("ext"), credential=SECRET)
    results = _race(stores, lambda: service.put_provider(provider("ext", display_name="새 이름")),
                    lambda: service.put_provider(provider("ext"), credential="the-replacing-secret"),
                    stores.registry, ["lock_provider", "get_provider"])
    assert not any(isinstance(value, Exception) for value in results.values()), results
    current = service.provider("ext")
    assert service.credential(current).reveal() == "the-replacing-secret"  # never the discarded one


def test_a_credential_change_resets_the_confirmed_capabilities(world):  # R21-2
    from indexer.model_registry.service import availability
    connection = world.service.put_provider(provider("ext"), credential=SECRET)
    checked = world.service.put_model(model("m1"))
    world.service.store.record_validation(checked, connection, availability("ready", world.clock.now()),
                                          ["text_generation"])
    world.service.put_provider(provider("ext"), credential="another-account-secret")
    assert set(world.service.get_model("m1").capabilities) == {"text_generation", "structured_output"}


def test_a_credential_set_by_the_operator_is_never_discarded(world):  # R26
    world.secrets_dir.mkdir(parents=True, exist_ok=True)
    (world.secrets_dir / "shared-key").write_text("operator-secret", encoding="utf-8")
    world.service.put_provider(provider("a", credential_ref="file:shared-key"))
    world.service.put_provider(provider("b", credential_ref="file:shared-key"))
    world.service.put_provider(provider("a"), credential="a-own-secret")
    assert (world.secrets_dir / "shared-key").exists()  # b still uses it
    assert world.service.credential(world.service.provider("b")).reveal() == "operator-secret"


def test_a_long_provider_id_can_store_a_credential(world):  # R27
    long_id = "p" * 110
    stored = world.service.put_provider(provider(long_id, base_url="https://long.example/v1"), credential=SECRET)
    assert world.service.credential(stored).reveal() == SECRET


def test_concurrent_model_writes_never_undo_each_other(stores, world):  # review: lost update
    service = _service_on(stores, world)
    service.put_provider(provider("ext"))
    service.put_model(model("m1", settings={"context_tokens": 8192}))
    # `first` pauses after the read it writes from (inside its transaction), `second` edits meanwhile.
    results = _race(stores, lambda: service.set_model_enabled("m1", False),
                    lambda: service.put_model(model("m1", settings={"context_tokens": 4096})),
                    stores.registry, ["get_model", "lock_model"], at=2)
    assert not any(isinstance(value, Exception) for value in results.values()), results
    current = service.get_model("m1")
    assert current.settings == {"context_tokens": 4096}  # the edit is not overwritten by the stale read


def test_task_defaults_and_a_connection_change_do_not_deadlock(stores, world):  # review: lock order
    service = _service_on(stores, world)
    service.put_provider(provider("ext"))
    service.put_model(model("m1"))
    service.put_model(model("m2"))
    service.set_model_enabled("m1", False)
    service.set_model_enabled("m1", True)  # the m1 row now lies after m2: an unordered scan locks m2 first
    results = _race(stores, lambda: service.put_provider(provider("ext", base_url="https://other.example/v1")),
                    lambda: service.put_task_defaults([(TaskType.ANSWER_GENERATION, "m2", ["m1"])], ADMIN),
                    stores.registry, ["record_validation"])
    assert not any(isinstance(value, Exception) for value in results.values()), results


def test_a_first_registration_that_meets_another_is_redone_on_its_row(world, monkeypatch):  # review: 3
    first = world.service.put_provider(provider("ext"), credential=SECRET)
    store = world.service.store
    original, calls = store.lock_provider, []

    def unseen_once(provider_id, *, exclusive):  # as if the other first registration had not committed yet
        calls.append(provider_id)
        return None if len(calls) == 1 else original(provider_id, exclusive=exclusive)
    monkeypatch.setattr(store, "lock_provider", unseen_once)
    second = world.service.put_provider(provider("ext"), credential="the-second-secret")
    assert len(calls) == 2  # rolled back and done again on the locked row
    assert world.service.credential(second).reveal() == "the-second-secret"
    assert not (world.secrets_dir / first.credential_ref.removeprefix("file:")).exists()  # no leaked file


def test_a_credential_file_that_cannot_be_removed_does_not_fail_the_change(world, monkeypatch):  # review: 4
    import pathlib
    first = world.service.put_provider(provider("ext"), credential=SECRET)
    original = pathlib.Path.unlink

    def refuse(path, *args, **kwargs):
        if path.name == first.credential_ref.removeprefix("file:"):
            raise PermissionError("read-only mount")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(pathlib.Path, "unlink", refuse)
    second = world.service.put_provider(provider("ext"), credential="the-second-secret")
    assert second.connection_version == 2 and world.service.provider("ext") == second


def test_a_model_locked_while_its_version_changes_is_still_found(stores, world):  # R19-3
    service = _service_on(stores, world)
    service.put_provider(provider("ext"))
    service.put_model(model("m1", settings={"context_tokens": 8192}))
    # `first` holds the model's lock and makes a new current version; `second` waits for the lock meanwhile.
    results = _race(stores, lambda: service.put_model(model("m1", settings={"context_tokens": 4096})),
                    lambda: service.set_model_enabled("m1", False),
                    stores.registry, ["lock_model"])
    assert not any(isinstance(value, Exception) for value in results.values()), results
    current = service.get_model("m1")
    assert current.enabled is False and current.settings == {"context_tokens": 4096}


def test_a_provider_locked_while_its_connection_changes_is_still_found(stores, world):  # R19-3
    service = _service_on(stores, world)
    service.put_provider(provider("ext"))
    results = _race(stores, lambda: service.put_provider(provider("ext", base_url="https://other.example/v1")),
                    lambda: service.put_model(model("m1")),
                    stores.registry, ["lock_provider"])
    assert not any(isinstance(value, Exception) for value in results.values()), results
    from indexer.model_registry.service import settings_hash
    stored, connection = service.get_model("m1"), service.provider("ext")
    assert connection.connection_version == 2
    assert stored.settings_hash == settings_hash(connection, stored.provider_model_name, dict(stored.settings))


def test_a_stored_credential_cannot_be_referred_to_by_another_provider(world):  # R26-1
    first = world.service.put_provider(provider("a"), credential=SECRET)
    with pytest.raises(ModelError) as caught:
        world.service.put_provider(provider("b", credential_ref=first.credential_ref))
    assert caught.value.code == "INVALID_REQUEST"
    world.service.put_provider(provider("a"), credential="a-replaced-secret")  # discarding it hurts nobody
    assert world.service.store.get_provider("b") is None


def test_a_call_runs_with_a_model_and_connection_of_one_moment(stores, world):  # R30
    from indexer.contract.common import DataPolicy
    from indexer.model_gateway.gateway import ModelCall, ModelGateway
    from indexer.model_registry.service import settings_hash
    service = _service_on(stores, world)
    service.put_provider(provider("ext"))
    service.put_model(model("m1"))
    gateway = ModelGateway(service, world.adapters, lambda ids: {})
    call = ModelCall(task_type=TaskType.ANSWER_GENERATION,
                     data_policy=DataPolicy(external_transfer="allowed", policy_version="p1"),
                     request_selection={TaskType.ANSWER_GENERATION: ["m1"]})
    # The decision pauses after its first registry read; a connection change commits meanwhile.
    results = _race(stores, lambda: gateway.decide(call),
                    lambda: service.put_provider(provider("ext", base_url="https://other.example/v1")),
                    stores.registry, ["get_model", "get_model_with_provider"])
    assert not any(isinstance(value, Exception) for value in results.values()), results
    assert results["second"].connection_version == 2  # the connection change itself succeeded
    decision = results["first"]
    assert decision.model.settings_hash == settings_hash(decision.provider, decision.model.provider_model_name,
                                                         dict(decision.model.settings))  # one moment, not mixed
