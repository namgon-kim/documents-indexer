"""One-time move of model settings into the registry (plan F-06 기존 설정 이전, group 4 X-06 steps 1–6).

| X-06 step | Source | Result |
|---|---|---|
| 1 | `*_api_key` of server settings, `parser_api_key` of parser profiles, `api_key` of embedding profiles | stored with the secret writer; the provider keeps only `credential_ref` |
| 2 | parser profiles + applied server `parser_*` | provider + `document_parser` model per profile; an applied setting that matches no profile becomes `parser-environment`; the active profile → `layout_analysis` default |
| 3 | server `embedding_*` + embedding profiles | `embedding` model with `model_id = profile_id`; server default → `embedding` default |
| 4 | `llm_base_url`, `llm_models`, `llm_model` | one connection, one `llm` model per name; `llm_model` → `answer_generation`, `query_rewrite` |
| 5 | `reranker_*` (unless `disabled`), `xlsx_structure_model` | `reranker` model + `reranking` default; `table_structure_inference` default (`xlsx_structure_model or llm_model`, as `xlsx_analysis` does) |
| 6 | — | `security_assessment` and `agent_reasoning` defaults are reported as pending decisions |

- Idempotent: unchanged providers and models keep their versions; an existing task default is never
  overwritten (it may have been changed by an operator after the first run) and is reported as kept.
- `dry_run=True` writes nothing and reports the same actions. Reports carry ids, actions and source key
  names only, never credential values or settings values.
- `data_location` is `external` unless the connection's host is in `local_hosts` given by the operator: a
  wrong `local` would let `external_transfer = denied` content leave (contract 1.7), so it is never guessed.
- Embedding space compatibility with existing indexes is checked separately per index
  (`model_gateway.embedding.legacy_compatibility`, group 2 P-06), not here.
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from indexer.contract.common import Actor
from indexer.contract.model_refs import TaskType
from indexer.contract.model_registry import ModelProvider, ModelType, RegisteredModel
from indexer.model_registry.service import ModelRegistryService, availability, credential_name, settings_hash
from indexer.parser_profiles import ENVIRONMENT_PROFILE_ID
from indexer.parser_profiles import FIELDS as PARSER_FIELDS
from indexer.store.registry.interface import next_model, next_provider

MIGRATION_ACTOR = Actor(actor_type="system", system_component="migration")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class LegacyModelSettings:
    """The model-related sources. `server` holds the effective server settings (`settings.effective_values`)."""
    server: Mapping[str, Any]
    parser_profiles: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    active_parser_profile: str | None = None
    embedding_profiles: Sequence[Mapping[str, Any]] = ()


@dataclass
class MigrationReport:
    dry_run: bool
    entries: list[dict[str, str]] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)

    def add(self, kind: str, item_id: str, action: str, **notes: str) -> None:
        self.entries.append({"kind": kind, "id": item_id, "action": action, **notes})

    def actions(self, action: str) -> list[str]:
        return [f"{entry['kind']}:{entry['id']}" for entry in self.entries if entry["action"] == action]


@dataclass(frozen=True)
class _Connection:
    provider: ModelProvider
    credential: str
    credential_source: str


def load_legacy_settings(config) -> LegacyModelSettings:
    """Read the sources through the existing modules. Credentials stay in memory only."""
    from indexer.embedding_profiles import ProfileDefinition
    from indexer.parser_profiles import ParserProfiles
    from indexer.settings import effective_values

    profiles = ParserProfiles(config.data_dir)
    path = config.data_dir / "embedding-profiles.json"
    embedding = []
    if path.exists():
        import json
        embedding = [ProfileDefinition.model_validate(item).model_dump()
                     for item in json.loads(path.read_text(encoding="utf-8"))]
    return LegacyModelSettings(effective_values(config), profiles.read(), profiles.active_id(), embedding)


def _location(base_url: str, local_hosts: frozenset[str]) -> str:
    try:
        host = httpx.URL(base_url).host
    except httpx.InvalidURL:
        return "external"
    return "local" if host in local_hosts else "external"


def _provider(provider_id: str, kind: str, name: str, base_url: str, local_hosts: frozenset[str]) -> ModelProvider:
    return ModelProvider(provider_id=provider_id, provider_kind=kind, display_name=name,
                         base_url=base_url.rstrip("/"), credential_ref=None,
                         data_location=_location(base_url, local_hosts), enabled=True, connection_version=0,
                         updated_at=_EPOCH)


def _model(model_id: str, provider_id: str, model_type: ModelType, name: str, display: str,
           settings: dict, enabled: bool = True) -> RegisteredModel:
    return RegisteredModel(model_id=model_id, model_version=0, provider_id=provider_id, model_type=model_type,
                           provider_model_name=name, display_name=display, settings=settings, capabilities=[],
                           enabled=enabled, availability=availability("ready"), settings_hash="")


def plan(legacy: LegacyModelSettings, local_hosts: frozenset[str] = frozenset()
         ) -> tuple[list[tuple[_Connection, list[RegisteredModel]]], dict[TaskType, str], list[str]]:
    """Providers with their models, task defaults to create and pending notes. Pure; reads no files."""
    server, items, defaults, pending = legacy.server, [], {}, []

    def parser(profile_id: str, row: Mapping[str, Any], name: str, source: str):
        provider_id = f"parser-{profile_id}"
        connection = _Connection(_provider(provider_id, row["parser_provider"], name, row["parser_base_url"],
                                           local_hosts), row.get("parser_api_key", ""), source)
        settings = {"mode": row["parser_mode"], "options": row.get("parser_options", ""),
                    "sync_timeout": row["parser_sync_timeout"]}
        return connection, [_model(provider_id, provider_id, ModelType.DOCUMENT_PARSER, row["parser_model"], name,
                                   settings)]

    applied = [pid for pid, row in legacy.parser_profiles.items()
               if all(row.get(key) == server.get(key) for key in PARSER_FIELDS)]
    for profile_id, row in legacy.parser_profiles.items():
        items.append(parser(profile_id, row, row.get("name") or profile_id, f"parser_profiles.{profile_id}.parser_api_key"))
    active = legacy.active_parser_profile if legacy.active_parser_profile in legacy.parser_profiles else None
    if server.get("parser_provider") and not applied:
        items.append(parser(ENVIRONMENT_PROFILE_ID, server, "서버 설정 파서", "server.parser_api_key"))
        applied = [ENVIRONMENT_PROFILE_ID]
    if active or applied:
        defaults[TaskType.LAYOUT_ANALYSIS] = f"parser-{active or applied[0]}"

    def embedding(profile_id: str, row: Mapping[str, Any], name: str, source: str, enabled: bool = True):
        provider_id = f"embedding-{profile_id}"
        connection = _Connection(_provider(provider_id, "openai_compatible", name, row["base_url"], local_hosts),
                                 row.get("api_key", ""), source)
        settings = {"document_model": row["document_model"], "query_model": row["query_model"],
                    "dimension_count": row["dimensions"], "max_input_bytes": row["max_input_bytes"],
                    "batch_size": row["batch_size"]}
        return connection, [_model(profile_id, provider_id, ModelType.EMBEDDING, row["document_model"], name,
                                   settings, enabled)]

    default_embedding = server["embedding_profile"]
    items.append(embedding(default_embedding, {
        "base_url": server["embedding_base_url"], "api_key": server.get("embedding_api_key", ""),
        "document_model": server["embedding_document_model"], "query_model": server["embedding_query_model"],
        "dimensions": server["embedding_dimensions"], "max_input_bytes": server["embedding_max_input_bytes"],
        "batch_size": server["embedding_batch_size"]}, server["embedding_document_model"], "server.embedding_api_key"))
    defaults[TaskType.EMBEDDING] = default_embedding
    for row in legacy.embedding_profiles:
        if row["profile_id"] == default_embedding:
            pending.append(f"embedding profile {row['profile_id']} has the server default id; not migrated")
            continue
        items.append(embedding(row["profile_id"], row, row["name"], f"embedding_profiles.{row['profile_id']}.api_key",
                               row.get("enabled", True)))

    llm_names = list(dict.fromkeys([server["llm_model"], *server.get("llm_models", [])]))
    structure = server.get("xlsx_structure_model") or server["llm_model"]
    if structure not in llm_names:
        llm_names.append(structure)
    llm = _Connection(_provider("llm", "openai_compatible", "대화 모델", server["llm_base_url"], local_hosts),
                      server.get("llm_api_key", ""), "server.llm_api_key")
    items.append((llm, [_model(f"llm-{name}", "llm", ModelType.LLM, name, name,
                               {"context_tokens": server["llm_context_tokens"]}) for name in llm_names]))
    defaults[TaskType.ANSWER_GENERATION] = defaults[TaskType.QUERY_REWRITE] = f"llm-{server['llm_model']}"
    defaults[TaskType.TABLE_STRUCTURE_INFERENCE] = f"llm-{structure}"

    if server.get("reranker_provider", "disabled") != "disabled":
        reranker = _Connection(_provider("reranker", server["reranker_provider"], "검색 재순위",
                                         server["reranker_base_url"], local_hosts),
                               server.get("reranker_api_key", ""), "server.reranker_api_key")
        model_id = f"reranker-{server['reranker_model']}"
        items.append((reranker, [_model(model_id, "reranker", ModelType.RERANKER, server["reranker_model"],
                                        server["reranker_model"], {})]))
        defaults[TaskType.RERANKING] = model_id
    pending.append("agent_reasoning default: decided by D-06")
    pending.append("security_assessment default: set after the group 1 assessment model decision")
    return items, defaults, pending


def _provider_action(service: ModelRegistryService, provider: ModelProvider) -> str:
    current = service.store.get_provider(provider.provider_id)
    if current is None:
        return "create"
    stored, new_version = next_provider(current, provider, current.updated_at)
    return "update" if new_version or stored is not current else "unchanged"


def _model_action(service: ModelRegistryService, provider: ModelProvider, model: RegisteredModel) -> str:
    current = service.store.get_model(model.model_id)
    if current is None:
        return "create"
    declared = service.catalog.spec(provider.provider_kind)
    capabilities = sorted(declared.capabilities.get(model.model_type, frozenset())) if declared else []
    candidate = model.model_copy(update={"capabilities": capabilities, "settings_hash": settings_hash(
        provider, model.provider_model_name, dict(model.settings))})
    _, new_version = next_model(current, candidate)
    return "update" if new_version else "unchanged"


def migrate_model_settings(legacy: LegacyModelSettings, service: ModelRegistryService, *, dry_run: bool,
                           local_hosts: frozenset[str] = frozenset(), actor: Actor = MIGRATION_ACTOR
                           ) -> MigrationReport:
    items, defaults, pending = plan(legacy, local_hosts)
    report = MigrationReport(dry_run=dry_run, pending=pending)
    writer = service.secret_writer
    if any(connection.credential for connection, _ in items) and writer is None:
        raise ValueError("a secret writer is needed to move credentials")
    for connection, models in items:
        provider = connection.provider
        current = service.store.get_provider(provider.provider_id)
        reference = current.credential_ref if current else None
        if connection.credential:
            reference = writer.reference(credential_name(provider.provider_id))
            report.add("credential", provider.provider_id, "would_store" if dry_run else "stored",
                       source=connection.credential_source, credential_ref=reference)
        # A re-run keeps what an operator changed after the first run (`enabled`, display name).
        keep = {"enabled": current.enabled, "display_name": current.display_name} if current else {}
        provider = provider.model_copy(update={"credential_ref": reference, **keep})
        action = _provider_action(service, provider)
        if action != "unchanged" and not dry_run:
            provider = service.put_provider(provider, credential=connection.credential or None)
        elif connection.credential and not dry_run:
            writer.store(credential_name(provider.provider_id), connection.credential)
        report.add("provider", provider.provider_id, action, provider_kind=provider.provider_kind,
                   data_location=provider.data_location)
        for model in models:
            existing = service.store.get_model(model.model_id)
            if existing is not None:
                model = model.model_copy(update={"enabled": existing.enabled, "display_name": existing.display_name})
            model_action = _model_action(service, provider, model)
            if model_action != "unchanged" and not dry_run:
                service.put_model(model)
            report.add("model", model.model_id, model_action, model_type=model.model_type.value)
    for task_type, model_id in defaults.items():
        current = service.task_default(task_type)
        if current is not None:
            action = "unchanged" if current.model_id == model_id and not current.fallback_model_ids else "kept_existing"
        else:
            action = "create"
            if not dry_run:
                service.put_task_default(task_type, model_id, [], actor, None)
        report.add("task_default", task_type.value, action, model_id=model_id)
    return report
