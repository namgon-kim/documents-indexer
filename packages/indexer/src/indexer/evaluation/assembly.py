"""The evaluation's wiring: the production stores, search and security services and gateway — the objects
`run-worker` uses — with a run store of its own (memory), so an evaluation never writes a run into the database."""
from collections.abc import Callable
from datetime import datetime

from indexer.agent.assembly import assemble_agent
from indexer.agent.service import AgentService
from indexer.agent.settings import AgentSettings
from indexer.store.base import MemoryDatabase, utc_now
from indexer.store.runs.memory import MemoryConversationStore, MemoryRunStore


def evaluation_agent(stores, search, security, gateway, *, settings: AgentSettings | None = None,
                     clock: Callable[[], datetime] = utc_now) -> AgentService:
    """`stores`, `search`, `security`, `gateway`: as `assemble_agent`."""
    database = MemoryDatabase()
    return assemble_agent(stores, search, security, gateway, settings=settings, clock=clock,
                          runs=MemoryRunStore(database, clock=clock),
                          conversations=MemoryConversationStore(database, clock=clock))
