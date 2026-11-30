"""Plan F-06 / X-06 settings → model registry one-time migration (synthetic sources only)."""
import json

import pytest
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.model_registry.migration import LegacyModelSettings, migrate_model_settings

from tests.support.models import make_world
from tests.support.store_data import ADMIN

KEYS = {"parser": "parser-KEY-1", "profile": "profile-KEY-2", "embedding": "embedding-KEY-3",
        "extra": "extra-KEY-4", "llm": "llm-KEY-5", "reranker": "rerank-KEY-6"}


def legacy(**server_changes) -> LegacyModelSettings:
    server = {
        "parser_provider": "upstage", "parser_base_url": "https://api.upstage.ai/v1", "parser_api_key": KEYS["parser"],
        "parser_model": "document-parse", "parser_mode": "enhanced", "parser_options": "", "parser_sync_timeout": 900,
        "embedding_base_url": "https://api.upstage.ai/v1", "embedding_api_key": KEYS["embedding"],
        "embedding_profile": "solar-2-v1", "embedding_document_model": "solar-passage",
        "embedding_query_model": "solar-query", "embedding_dimensions": 1024, "embedding_max_input_bytes": 3800,
        "embedding_batch_size": 24, "llm_base_url": "http://llm.internal/v1", "llm_api_key": KEYS["llm"],
        "llm_model": "gpt-a", "llm_models": ["gpt-a", "gpt-b"], "llm_context_tokens": 131072,
        "xlsx_structure_model": "", "reranker_provider": "cohere", "reranker_base_url": "https://api.cohere.com/v2",
        "reranker_api_key": KEYS["reranker"], "reranker_model": "rerank-v3.5"} | server_changes
    profiles = {"paddle": {"name": "Paddle", "parser_provider": "paddle_vl", "parser_base_url": "http://paddle.local",
                           "parser_api_key": KEYS["profile"], "parser_model": "paddle-vl", "parser_mode": "standard",
                           "parser_options": "image_timeout_seconds=60", "parser_sync_timeout": 600}}
    embedding = [{"profile_id": "bge-m3", "name": "BGE", "base_url": "http://emb.internal/v1", "api_key": KEYS["extra"],
                  "document_model": "bge-m3", "query_model": "bge-m3", "dimensions": 1024, "max_input_bytes": 8000,
                  "batch_size": 16, "enabled": False}]
    return LegacyModelSettings(server, profiles, None, embedding)


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


def no_values(text: str):
    for value in KEYS.values():
        assert value not in text


def test_x06_dry_run_writes_nothing_and_reports_no_values(world):
    report = migrate_model_settings(legacy(), world.service, dry_run=True)
    assert report.dry_run and not world.service.store.list_models() and not world.secrets_dir.exists()
    assert world.service.store.get_task_defaults() == []
    no_values(json.dumps(report.entries) + json.dumps(report.pending))
    assert {entry["action"] for entry in report.entries} == {"create", "would_store"}
    assert len(report.actions("would_store")) == 6


def test_x06_migration_creates_registry_entries_and_moves_credentials(world):
    report = migrate_model_settings(legacy(), world.service, dry_run=False,
                                    local_hosts=frozenset({"llm.internal", "paddle.local"}))
    no_values(json.dumps(report.entries))
    store = world.service.store
    assert sorted(model.model_id for model in store.list_models()) == [
        "bge-m3", "llm-gpt-a", "llm-gpt-b", "parser-environment", "parser-paddle", "reranker-rerank-v3.5", "solar-2-v1"]
    # Step 1: only references are stored; the values are in the secret store.
    llm = store.get_provider("llm")
    assert llm.credential_ref == "file:provider-llm" and llm.data_location == "local"
    assert (world.secrets_dir / "provider-llm").read_text() == KEYS["llm"]
    assert store.get_provider("embedding-solar-2-v1").data_location == "external"  # never guessed local
    no_values(json.dumps([item.to_contract() for item in store.list_models()], default=str))
    # Step 2: the applied server parser matches no profile → environment entry, which is the layout default.
    paddle = store.get_model("parser-paddle")
    assert paddle.settings == {"mode": "standard", "options": "image_timeout_seconds=60", "sync_timeout": 600}
    # Step 3: embedding profile id is the model id; a disabled profile stays disabled.
    assert store.get_model("solar-2-v1").settings["dimension_count"] == 1024
    assert store.get_model("bge-m3").enabled is False
    defaults = {item.task_type: item.model_id for item in store.get_task_defaults()}
    assert defaults == {TaskType.LAYOUT_ANALYSIS: "parser-environment", TaskType.EMBEDDING: "solar-2-v1",
                        TaskType.ANSWER_GENERATION: "llm-gpt-a", TaskType.QUERY_REWRITE: "llm-gpt-a",
                        TaskType.TABLE_STRUCTURE_INFERENCE: "llm-gpt-a", TaskType.RERANKING: "reranker-rerank-v3.5"}
    assert any("security_assessment" in item for item in report.pending)
    assert any("agent_reasoning" in item for item in report.pending)


def test_x06_rerun_is_idempotent_and_keeps_operator_changes(world):
    migrate_model_settings(legacy(), world.service, dry_run=False)
    versions = {model.model_id: model.model_version for model in world.service.store.list_models()}
    connections = {"llm": world.service.store.get_provider("llm").connection_version}
    world.service.set_model_enabled("llm-gpt-b", False)
    world.service.put_task_default(TaskType.ANSWER_GENERATION, "llm-gpt-b", [], ADMIN,
                                   world.service.task_default(TaskType.ANSWER_GENERATION).updated_at)
    dry = migrate_model_settings(legacy(), world.service, dry_run=True)
    again = migrate_model_settings(legacy(), world.service, dry_run=False)
    for report in (dry, again):
        assert not report.actions("create") and not report.actions("update")
        assert report.actions("kept_existing") == ["task_default:answer_generation"]
    assert {model.model_id: model.model_version for model in world.service.store.list_models()} == versions
    assert world.service.store.get_provider("llm").connection_version == connections["llm"]
    assert world.service.get_model("llm-gpt-b").enabled is False
    assert world.service.task_default(TaskType.ANSWER_GENERATION).model_id == "llm-gpt-b"


def test_x06_changed_source_creates_new_version_and_matching_parser_profile_is_reused(world):
    migrate_model_settings(legacy(), world.service, dry_run=False)
    changed = legacy(llm_context_tokens=65536)
    report = migrate_model_settings(changed, world.service, dry_run=False)
    assert "model:llm-gpt-a" in report.actions("update")
    assert world.service.get_model("llm-gpt-a").model_version == 2
    assert world.service.get_model(ModelRef(model_id="llm-gpt-a", model_version=1)).settings == {
        "context_tokens": 131072}
    other = make_world(world.secrets_dir.parent / "other")
    source = legacy(parser_provider="paddle_vl", parser_base_url="http://paddle.local", parser_api_key=KEYS["profile"],
                    parser_model="paddle-vl", parser_mode="standard", parser_options="image_timeout_seconds=60",
                    parser_sync_timeout=600, reranker_provider="disabled", xlsx_structure_model="gpt-c")
    migrate_model_settings(source, other.service, dry_run=False)
    ids = {model.model_id for model in other.service.store.list_models()}
    assert "parser-environment" not in ids and "reranker-rerank-v3.5" not in ids and "llm-gpt-c" in ids
    defaults = {item.task_type: item.model_id for item in other.service.store.get_task_defaults()}
    assert defaults[TaskType.LAYOUT_ANALYSIS] == "parser-paddle"
    assert defaults[TaskType.TABLE_STRUCTURE_INFERENCE] == "llm-gpt-c"
