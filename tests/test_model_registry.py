"""Contract 1.10 model registration service (plan F-06 model_registry) and the secret provider."""
import json
import logging

import pytest
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.model_registry.errors import ModelError
from indexer.model_registry.secrets import (
    EnvironmentSecretProvider,
    MountedFileSecretProvider,
    Secret,
    SecretUnavailable,
)
from indexer.model_registry.service import NoExternalReferences

from tests.support.models import SECRET, make_world, model, provider
from tests.support.store_data import ADMIN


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
    assert reference == "file:provider-x" and files.resolve(reference) == Secret(SECRET)
    assert (tmp_path / "provider-x").stat().st_mode & 0o777 == 0o600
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
    assert stored.credential_ref == "file:provider-ext" and stored.connection_version == 1
    for text in (repr(stored), stored.model_dump_json(), json.dumps(stored.to_contract(), default=str), caplog.text):
        assert SECRET not in text
    kept = world.service.put_provider(provider("ext", display_name="Renamed"))
    assert kept.credential_ref == "file:provider-ext" and kept.connection_version == 1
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
    (world.secrets_dir / "provider-ext").unlink()
    outcome = world.service.validate_provider("ext")
    assert not outcome.ok and outcome.error.code == "PROVIDER_VALIDATION_FAILED"
    for text in (outcome.error.model_dump_json(), failed.model_dump_json(), caplog.text):
        assert SECRET not in text


def test_1_10_task_default_requires_matching_type(world):
    world.service.put_provider(provider("ext"))
    world.service.put_model(model("m1"))
    world.service.put_model(model("e1", model_type="embedding"))
    with pytest.raises(ModelError) as caught:
        world.service.put_task_default(TaskType.ANSWER_GENERATION, "e1", [], ADMIN, None)
    assert caught.value.code == "MODEL_TYPE_MISMATCH"
    with pytest.raises(ModelError) as caught:
        world.service.put_task_default(TaskType.ANSWER_GENERATION, "missing", [], ADMIN, None)
    assert caught.value.code == "MODEL_NOT_FOUND"
    with pytest.raises(ModelError) as caught:
        world.service.put_task_default(TaskType.ANSWER_GENERATION, "m1", ["m1"], ADMIN, None)
    assert caught.value.code == "INVALID_REQUEST"
    default = world.service.put_task_default(TaskType.ANSWER_GENERATION, "m1", [], ADMIN, None)
    assert world.service.task_default(TaskType.ANSWER_GENERATION) == default


class Referenced(NoExternalReferences):
    def model_references(self, model_id):
        return ["processing_history"] if model_id == "m2" else []


def test_1_10_delete_refused_while_referenced(world):
    world.service.references = Referenced()
    world.service.put_provider(provider("ext"))
    world.service.put_model(model("m1"))
    world.service.put_model(model("m2"))
    world.service.put_model(model("m3"))
    world.service.put_task_default(TaskType.ANSWER_GENERATION, "m3", ["m1"], ADMIN, None)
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
