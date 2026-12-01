"""Wiring of the ingestion services over one store set (memory for tests and development, PostgreSQL for runs).

`Ingestion` is what an entrypoint holds: `upload` (registration), `control` (3.14 and the approval hook),
`security` (approval decisions go through `security.decide`, whose `on_approved` resumes held documents) and
`worker()` (the job loop). Every entrypoint uses these same objects (AGENTS.md: one core path).
"""
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from indexer.contract.jobs import JobKind
from indexer.ingestion.runtime import IngestionRuntime, IngestionSettings, IngestionStores, ModelInvoker
from indexer.ingestion.scheduler.control import IngestionControl
from indexer.ingestion.scheduler.runner import IngestWorker
from indexer.ingestion.upload import UploadService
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

    def worker(self, *, owner: str | None = None, kinds: Collection[JobKind] | None = None) -> IngestWorker:
        if self.runtime.settings.quality is None:
            raise ValueError("the ingestion worker needs the operator's quality policy (IngestionSettings.quality)")
        return IngestWorker(self.runtime, owner=owner, kinds=kinds)


def assemble(stores: IngestionStores, settings: IngestionSettings, base_instructions: BaseInstructions, *,
             assessor: Assessor | None = None, gateway: ModelInvoker | None = None, clock: Clock = utc_now,
             **security_options) -> Ingestion:
    control: list[IngestionControl] = []
    security = SecurityService(stores.security, stores.documents, base_instructions, assessor, clock=clock,
                               on_approved=lambda document_id, state: control[0].on_approved(document_id, state),
                               transaction=stores.db.transaction,
                               **security_options)
    runtime = IngestionRuntime(stores, security, settings, gateway, clock)
    control.append(IngestionControl(runtime))
    return Ingestion(runtime, control[0], UploadService(runtime))


def memory_stores(objects_root: Path, *, clock: Clock = utc_now) -> IngestionStores:
    from indexer.store.documents.memory import MemoryDocumentStore
    from indexer.store.jobs.memory import MemoryJobStore
    from indexer.store.model.memory import MemoryModelStore
    from indexer.store.publication.memory import MemoryPublicationStore
    from indexer.store.security.memory import MemorySecurityStore

    db = MemoryDatabase()
    return IngestionStores(db, MemoryDocumentStore(db, clock=clock), MemorySecurityStore(db, clock=clock),
                           MemoryJobStore(db, clock=clock), MemoryModelStore(db, clock=clock),
                           MemoryPublicationStore(db, clock=clock), FileSystemObjectStore(objects_root))


def postgres_stores(db, objects_root: Path, *, clock: Clock = utc_now) -> IngestionStores:
    """`db`: a migrated `store.db.Database`."""
    from indexer.store.documents.postgres import PostgresDocumentStore
    from indexer.store.jobs.postgres import PostgresJobStore
    from indexer.store.model.postgres import PostgresModelStore
    from indexer.store.publication.postgres import PostgresPublicationStore
    from indexer.store.security.postgres import PostgresSecurityStore

    return IngestionStores(db, PostgresDocumentStore(db, clock=clock), PostgresSecurityStore(db, clock=clock),
                           PostgresJobStore(db, clock=clock), PostgresModelStore(db, clock=clock),
                           PostgresPublicationStore(db, clock=clock), FileSystemObjectStore(objects_root))
