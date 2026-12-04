"""Store sets for the store contract tests: the same tests run on memory and PostgreSQL (plan F-03·F-12)."""
from dataclasses import dataclass
from typing import Any

from indexer.store.base import MemoryDatabase

from tests.support.faults import FakeClock


@dataclass
class StoreSet:
    db: Any
    clock: FakeClock
    documents: Any
    security: Any
    runs: Any
    conversations: Any
    registry: Any
    models: Any
    datasets: Any


def memory_stores(request) -> StoreSet:
    from indexer.store.datasets.memory import MemoryTableDatasetStore
    from indexer.store.documents.memory import MemoryDocumentStore
    from indexer.store.model.memory import MemoryModelStore
    from indexer.store.registry.memory import MemoryModelRegistryStore
    from indexer.store.runs.memory import MemoryConversationStore, MemoryRunStore
    from indexer.store.security.memory import MemorySecurityStore

    db, clock = MemoryDatabase(), FakeClock()
    models = MemoryModelStore(db, clock=clock.now)
    return StoreSet(db, clock, MemoryDocumentStore(db, clock=clock.now), MemorySecurityStore(db, clock=clock.now),
                    MemoryRunStore(db, clock=clock.now), MemoryConversationStore(db, clock=clock.now),
                    MemoryModelRegistryStore(db, clock=clock.now), models,
                    MemoryTableDatasetStore(db, models, clock=clock.now))


def postgres_database(request):
    """A migrated `Database` whose store schemas are prefixed with the test's isolated schema name."""
    dsn = request.getfixturevalue("pg_dsn")
    conn = request.getfixturevalue("pg_conn")
    from indexer.store.db import Database, migrate

    schema = conn.execute("SELECT current_schema()").fetchone()[0]
    conn.commit()
    db = Database.from_url(dsn, schema_prefix=f"{schema}_", max_size=4)

    def cleanup():
        db.close()
        conn.rollback()
        for name in db.schemas.values():
            conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        conn.commit()

    request.addfinalizer(cleanup)
    migrate(db)
    return db


def postgres_stores(request) -> StoreSet:
    from indexer.store.datasets.postgres import PostgresTableDatasetStore
    from indexer.store.documents.postgres import PostgresDocumentStore
    from indexer.store.model.postgres import PostgresModelStore
    from indexer.store.registry.postgres import PostgresModelRegistryStore
    from indexer.store.runs.postgres import PostgresConversationStore, PostgresRunStore
    from indexer.store.security.postgres import PostgresSecurityStore

    db, clock = postgres_database(request), FakeClock()
    models = PostgresModelStore(db, clock=clock.now)
    return StoreSet(db, clock, PostgresDocumentStore(db, clock=clock.now), PostgresSecurityStore(db, clock=clock.now),
                    PostgresRunStore(db, clock=clock.now), PostgresConversationStore(db, clock=clock.now),
                    PostgresModelRegistryStore(db, clock=clock.now), models,
                    PostgresTableDatasetStore(db, models, clock=clock.now))
