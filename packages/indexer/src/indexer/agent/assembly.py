"""Wiring of the run service over a store set and the services the tools use (one core path for the API,
`run-worker` and tests, AGENTS.md)."""
from collections.abc import Callable
from datetime import datetime

from indexer.agent.llm import ModelCaller
from indexer.agent.runtime import AgentDeps
from indexer.agent.service import AgentService
from indexer.agent.settings import AgentSettings
from indexer.datasets.access import shared_access
from indexer.store.base import MemoryDatabase, utc_now
from indexer.tools import ToolExecutor


def run_stores(db, clock: Callable[[], datetime] = utc_now):
    """RunStore and ConversationStore over the same database as the other stores."""
    if isinstance(db, MemoryDatabase):
        from indexer.store.runs.memory import MemoryConversationStore, MemoryRunStore

        return MemoryRunStore(db, clock=clock), MemoryConversationStore(db, clock=clock)
    from indexer.store.runs.postgres import PostgresConversationStore, PostgresRunStore

    return PostgresRunStore(db, clock=clock), PostgresConversationStore(db, clock=clock)


def assemble_agent(stores, search, security, gateway, *, runs=None, conversations=None,
                   settings: AgentSettings | None = None, clock: Callable[[], datetime] = utc_now) -> AgentService:
    """`stores`: the document, publication, model and dataset stores (`IngestionStores`); `search`: the search
    service; `security`: the security service (pre-provision checks); `gateway`: the model gateway."""
    settings = settings or AgentSettings()
    if runs is None or conversations is None:
        runs, conversations = run_stores(stores.db, clock)
    datasets = shared_access(stores)
    executor = ToolExecutor(stores.documents, stores.publication, stores.models, datasets, search, security, runs)
    deps = AgentDeps(runs, conversations, stores.documents, stores.publication, stores.models, datasets,
                     executor, ModelCaller(gateway, settings.model_timeout_seconds), settings, clock)
    service = AgentService(deps, search, security)
    deps.history = service.history
    return service
