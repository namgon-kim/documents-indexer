"""What a job handler gets: its lease (`JobFence`), checkpoints and the one transaction that finishes it.

- `checkpoint()` renews the lease (`STALE_WORKER` once the lease was revoked or reclaimed) and stops the job at a
  job boundary (group 1 I-05 구현 결정) when the document was deleted (`cancelled`), paused (`paused`) or its
  approval became `pending`/`rejected` (`queued` again: it waits for the decision, contract 3.12 임대 조건).
- `keep_alive()` renews the lease in the background while the handler runs (the runner wraps every handler), so
  only a stopped or hung process loses it.
- `put_object()` stores an output and removes it again when the document was deleted meanwhile.
- `finish()` changes the processing phase, enqueues the successors and completes the job in one transaction,
  in the lock order of the stores (document rows, then job rows). Every write carries the fence.
Handlers raise `failures.DocumentFailed` for a document failure before the basic publication (3.1 `failed`)
and `failures.RetryLater` for transient conditions; the runner records both.
"""
import tempfile
import threading
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from indexer.contract.common import DataPolicy, DocumentId
from indexer.contract.documents import Document
from indexer.contract.ingestion import ApprovalState, ProcessingPhase
from indexer.contract.jobs import JobStatus
from indexer.ingestion.failures import JobStopped
from indexer.ingestion.runtime import IngestionRuntime
from indexer.model_gateway.policy import combined_policy
from indexer.store.documents.interface import DocumentRecord
from indexer.store.errors import StoreError
from indexer.store.jobs.interface import JobFence, JobRecord, NewJob
from indexer.store.objects.interface import CHUNK_SIZE


@dataclass
class JobContext:
    runtime: IngestionRuntime
    record: JobRecord
    fence: JobFence
    owner: str

    @property
    def document_id(self) -> DocumentId:
        return self.record.job.document_id

    @property
    def payload(self) -> dict[str, Any]:
        return self.record.payload

    def document(self) -> DocumentRecord:
        record = self.runtime.stores.documents.get_document(self.document_id)
        if record is None or record.deleted_at is not None:
            raise JobStopped(JobStatus.CANCELLED)
        return record

    @property
    def request_policy(self) -> DataPolicy | None:
        """The requester's policy a reprocess carries (`payload.data_policy`, 3.12); None for the first pass."""
        found = self.payload.get("data_policy")
        return DataPolicy.model_validate(found) if found else None

    def processing_document(self, record: DocumentRecord) -> Document:
        """The document as the job's model calls see it: its own policy combined with the requester's policy a
        reprocess carries (1.7: the more restrictive wins), so no extract, assessment or embedding call of a
        reprocess goes out where its requester denied external transfer."""
        requested = self.request_policy
        if requested is None:
            return record.document
        return record.document.model_copy(update={
            "data_policy": combined_policy(record.document.data_policy, requested)})

    def checkpoint(self, *, approval_gate: bool = True) -> DocumentRecord:
        stores = self.runtime.stores
        stores.jobs.renew(self.fence, self.runtime.settings.lease_ttl)
        record = self.document()
        processing = stores.documents.get_processing_state(self.document_id)
        if processing is not None and processing.pause is not None:
            raise JobStopped(JobStatus.PAUSED)
        if approval_gate and record.document.security.approval_state in (ApprovalState.PENDING,
                                                                         ApprovalState.REJECTED):
            raise JobStopped(JobStatus.QUEUED)
        return record

    def finish(self, result: Mapping[str, Any] | None = None, *, phase: ProcessingPhase | None = None,
               expected: Collection[ProcessingPhase] = (), next_jobs: Iterable[NewJob] = (),
               quality_warnings: list[str] | None = None) -> JobRecord:
        stores = self.runtime.stores
        with stores.db.transaction():
            if phase is not None:
                stores.documents.transition(self.document_id, phase, expected=expected, fence=self.fence,
                                            quality_warnings=quality_warnings)
            for new in next_jobs:
                stores.jobs.enqueue(new)
            return stores.jobs.complete(self.fence, result)

    def put_object(self, key: str, stream: BinaryIO) -> str:
        """Store a job output under the document's prefix. The object store has no fence, so the document is
        checked after the write: a document deleted meanwhile (its delete job may already have listed the keys)
        gets the object removed again and the job stops (`cancelled`, 4.6: nothing stays after deletion)."""
        key = self.runtime.stores.objects.put(key, stream)
        record = self.runtime.stores.documents.get_document(self.document_id)
        if record is None or record.deleted_at is not None:
            self.runtime.stores.objects.delete(key)
            raise JobStopped(JobStatus.CANCELLED)
        return key

    @contextmanager
    def keep_alive(self) -> Iterator[None]:
        """Renew the lease in the background during one long call (a parser run longer than the lease TTL).
        A lost lease stops the renewal; the next checkpoint or fenced write reports `STALE_WORKER`."""
        stop = threading.Event()
        ttl = self.runtime.settings.lease_ttl
        interval = max(ttl.total_seconds() / 3, 1.0)

        def renew() -> None:
            while not stop.wait(interval):
                try:
                    self.runtime.stores.jobs.renew(self.fence, ttl)
                except StoreError:
                    return

        thread = threading.Thread(target=renew, name=f"lease-{self.record.job_id}", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    @contextmanager
    def source_file(self, record: DocumentRecord) -> Iterator[Path]:
        """The stored source as a local file for libraries that need a path (deleted after use)."""
        source = record.document.file
        suffix = Path(source.file_name).suffix
        with tempfile.TemporaryDirectory(prefix="ingest-") as folder:
            path = Path(folder) / f"source{suffix}"
            with self.runtime.stores.objects.get(source.object_key) as stream, path.open("wb") as target:
                while chunk := stream.read(CHUNK_SIZE):
                    target.write(chunk)
            yield path
