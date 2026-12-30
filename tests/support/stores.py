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
    """A `Database` over the test process's migrated store schemas, empty at the start of the test (a second call
    in one test sees the same data). Each call has a pool of its own, closed after the test, so work a test leaves
    behind cannot write into the next one. A test must not change the schema: later tests share it."""
    from indexer.store.db import Database

    db = Database.from_url(request.getfixturevalue("pg_dsn"),
                           schema_prefix=request.getfixturevalue("pg_schema_prefix"), max_size=4)
    request.addfinalizer(db.close)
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


def change_events(documents, document_id: str) -> list:
    """The recorded `DocumentChangeEvent`s of a document, in the order they were recorded."""
    from indexer.contract.jobs import DocumentChangeEvent
    from indexer.store.documents.memory import CHANGES, MemoryDocumentStore

    db = documents._db
    with db.transaction() as conn:
        if isinstance(documents, MemoryDocumentStore):
            return list(db.table(CHANGES).get(document_id, ()))
        rows = db.all(conn, """SELECT record FROM {documents}.change_events WHERE document_id = %s
            ORDER BY recorded_seq""", (document_id,))
        return [DocumentChangeEvent.model_validate(row["record"]) for row in rows]
