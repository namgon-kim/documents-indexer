"""Wiring of the ingestion services over one store set (memory for tests and development, PostgreSQL for runs).

`Ingestion` is what an entrypoint holds: `upload` (registration), `control` (3.14 and the approval hook),
`security` (approval decisions go through `security.decide`, whose `on_approved` resumes documents its `on_assessed`
held), `search` (read snapshots and searches over the published indexes) and `worker()` (the job loop). Every
entrypoint uses these same objects (AGENTS.md: one core path); a process that only answers questions takes `query_services`.
"""
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from indexer.contract.jobs import JobKind
from indexer.ingestion.runtime import IngestionRuntime, IngestionSettings, IngestionStores, ModelInvoker
from indexer.ingestion.scheduler.control import IngestionControl
from indexer.ingestion.scheduler.runner import IngestWorker
from indexer.ingestion.upload import UploadService
from indexer.search.indexing import SearchIndexes
from indexer.search.service import SearchService
from indexer.security import Assessor, BaseInstructions, SecurityService
from indexer.store.base import Clock, MemoryDatabase, utc_now
from indexer.store.objects.filesystem import FileSystemObjectStore


@dataclass
class Ingestion:
    runtime: IngestionRuntime
    control: IngestionControl
    upload: UploadService

    @property
    def security(self) -> SecurityService:
        return self.runtime.security

    @property
    def search(self) -> SearchService:
        """The internal search service (contract 5; used by the `search` tool, no endpoint of its own, 10.2)."""
        return search_service(self.runtime.stores, self.runtime.gateway, self.runtime.clock)

    def worker(self, *, owner: str | None = None, kinds: Collection[JobKind] | None = None) -> IngestWorker:
        if self.runtime.settings.quality is None:
            raise ValueError("the ingestion worker needs the operator's quality policy (IngestionSettings.quality)")
        return IngestWorker(self.runtime, owner=owner, kinds=kinds)


def assemble(stores: IngestionStores, settings: IngestionSettings, base_instructions: BaseInstructions | None, *,
             assessor: Assessor | None = None, gateway: ModelInvoker | None = None, clock: Clock = utc_now,
             **security_options) -> Ingestion:
    control: list[IngestionControl] = []
    security = SecurityService(stores.security, stores.documents, base_instructions, assessor, clock=clock,
                               on_assessed=lambda document_id, state: control[0].on_assessed(document_id, state),
                               on_approved=lambda document_id, state: control[0].on_approved(document_id, state),
                               on_rejected=lambda document_id, state: control[0].on_rejected(document_id, state),
                               transaction=stores.db.transaction,
                               **security_options)
    runtime = IngestionRuntime(stores, security, settings, gateway, clock)
    control.append(IngestionControl(runtime))
    return Ingestion(runtime, control[0], UploadService(runtime))


def search_service(stores: IngestionStores, gateway: ModelInvoker | None, clock: Clock = utc_now) -> SearchService:
    return SearchService(stores.documents, stores.publication, stores.models, stores.indexes, gateway, clock,
                         datasets=dataset_access(stores))


def query_services(stores: IngestionStores, gateway: ModelInvoker) -> tuple[SearchService, SecurityService]:
    """Search and the approval check of a process that only answers questions. Its security service takes no
    base instructions and no assessor: documents are assessed by `ingest-worker` alone (contract 3.13)."""
    return search_service(stores, gateway), SecurityService(stores.security, stores.documents)


def vector_index(qdrant_url: str | None = None, *, prefix: str = "rep_"):
    """The vector store of the dense channels: a Qdrant server, or Qdrant's local in-process mode (memory)."""
    from qdrant_client import QdrantClient

    from indexer.search.vector_index import QdrantVectorIndex

    return QdrantVectorIndex(QdrantClient(url=qdrant_url) if qdrant_url else QdrantClient(":memory:"), prefix=prefix)


def dataset_access(stores: IngestionStores):
    """The table dataset access of these stores (`datasets.access.shared_access`)."""
    from indexer.datasets.access import shared_access

    return shared_access(stores)


def memory_stores(objects_root: Path, *, clock: Clock = utc_now, vectors=None) -> IngestionStores:
    from indexer.search.lexical_index import MemoryLexicalIndex
    from indexer.store.datasets.memory import MemoryTableDatasetStore
    from indexer.store.documents.memory import MemoryDocumentStore
    from indexer.store.jobs.memory import MemoryJobStore
    from indexer.store.model.memory import MemoryModelStore
    from indexer.store.publication.memory import MemoryPublicationStore
    from indexer.store.security.memory import MemorySecurityStore

    db = MemoryDatabase()
    models = MemoryModelStore(db, clock=clock)
    return IngestionStores(db, MemoryDocumentStore(db, clock=clock), MemorySecurityStore(db, clock=clock),
                           MemoryJobStore(db, clock=clock), models, MemoryPublicationStore(db, clock=clock),
                           FileSystemObjectStore(objects_root),
                           SearchIndexes(MemoryLexicalIndex(db), vectors if vectors is not None else vector_index()),
                           MemoryTableDatasetStore(db, models, clock=clock))


def postgres_stores(db, objects_root: Path, *, clock: Clock = utc_now, vectors=None) -> IngestionStores:
    """`db`: a migrated `store.db.Database`; `vectors`: the Qdrant index of the dense channels (None: BM25 only)."""
    from indexer.search.lexical_index import PostgresLexicalIndex
    from indexer.store.datasets.postgres import PostgresTableDatasetStore
    from indexer.store.documents.postgres import PostgresDocumentStore
    from indexer.store.jobs.postgres import PostgresJobStore
    from indexer.store.model.postgres import PostgresModelStore
    from indexer.store.publication.postgres import PostgresPublicationStore
    from indexer.store.security.postgres import PostgresSecurityStore

    models = PostgresModelStore(db, clock=clock)
    if vectors is not None:  # membership changes of every worker process serialize on the database
        from indexer.search.vector_index import postgres_membership_lock

        vectors.use_membership_lock(postgres_membership_lock(db))
    return IngestionStores(db, PostgresDocumentStore(db, clock=clock), PostgresSecurityStore(db, clock=clock),
                           PostgresJobStore(db, clock=clock), models, PostgresPublicationStore(db, clock=clock),
                           FileSystemObjectStore(objects_root),
                           SearchIndexes(PostgresLexicalIndex(db), vectors),
                           PostgresTableDatasetStore(db, models, clock=clock))
