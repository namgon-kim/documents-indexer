"""What a job handler gets: its lease (`JobFence`), checkpoints and the one transaction that finishes it.

- `checkpoint()` renews the lease (`STALE_WORKER` once the lease was revoked or reclaimed) and stops the job at a
  job boundary (group 1 I-05 구현 결정) when the document was deleted (`cancelled`), paused (`paused`) or its
  approval became `pending`/`rejected` (`queued` again: it waits for the decision, contract 3.12 임대 조건).
- `keep_alive()` renews the lease in the background while the handler runs (the runner wraps every handler), so
  only a stopped or hung process loses it. The lease says the worker is alive, nothing more: how long one external
  call may take is `await_call`'s deadline, and what the job has done is in its `progress`.
- `await_call()` runs one external call in its own thread and waits for it, checking every `control_poll_seconds`
  what makes its result useless: a lost lease or a deleted document end the wait at once. The call's deadline runs
  from the moment its request goes out (`CallGate.begin`), not while it waits for its turn under the provider's
  concurrency cap: past the deadline after sending it ends with `CallTimedOut`; a call still waiting for its turn
  after the deadline is withdrawn unsent (`CallNotSent`), and any wait that ends early withdraws a call not yet
  sent, so nothing goes out after the job stopped waiting. A pause, an approval hold or a worker shutdown waits for the call in flight (within
  its deadline), so its result is kept and nothing is sent twice; the job then stops at its next checkpoint, which
  also parks the job `queued` when the worker shuts down. A call left behind runs on to its own HTTP timeout, since
  a synchronous provider cannot be told to stop; it keeps its provider slot (`ProviderLimiter`) until then, and
  its result is dropped.
- `put_object()` stores an output and removes it again when the document was deleted meanwhile.
- `finish()` changes the processing phase, enqueues the successors and completes the job in one transaction,
  in the lock order of the stores (document rows, then job rows). Every write carries the fence.
Handlers raise `failures.DocumentFailed` for a document failure before the basic publication (3.1 `failed`)
and `failures.RetryLater` for transient conditions; the runner records both.
"""
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

from indexer.contract.common import DataPolicy, DocumentId
from indexer.contract.documents import Document
from indexer.contract.ingestion import ApprovalState, ProcessingPhase
from indexer.contract.jobs import JobStatus
from indexer.ingestion.failures import CallNotSent, CallTimedOut, JobStopped
from indexer.ingestion.runtime import IngestionRuntime
from indexer.model_gateway.policy import combined_policy
from indexer.store.documents.interface import DocumentRecord
from indexer.store.errors import StoreError
from indexer.store.jobs.interface import JobFence, JobRecord, NewJob
from indexer.store.objects.interface import CHUNK_SIZE

T = TypeVar("T")

class CallGate:
    """Handed to an external call: `begin()` right before its request goes out starts the call's deadline, and
    refuses (`CallNotSent`) once the job withdrew the call."""

    def __init__(self):
        self._lock = threading.Lock()
        self.sent_at: float | None = None
        self.withdrawn = False

    def begin(self) -> None:
        with self._lock:
            if self.withdrawn:
                raise CallNotSent()
            self.sent_at = time.monotonic()

    def withdraw(self) -> bool:
        """True when the request had not gone out (it never will)."""
        with self._lock:
            self.withdrawn = self.sent_at is None
            return self.withdrawn


@dataclass
class JobContext:
    runtime: IngestionRuntime
    record: JobRecord
    fence: JobFence
    owner: str
    stopping: threading.Event | None = None  # set when the worker shuts down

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
        if self.stopping is not None and self.stopping.is_set():  # the worker shuts down: another one resumes
            raise JobStopped(JobStatus.QUEUED)
        processing = stores.documents.get_processing_state(self.document_id)
        if processing is not None and processing.pause is not None:
            raise JobStopped(JobStatus.PAUSED)
        if approval_gate and record.document.security.approval_state in (ApprovalState.PENDING,
                                                                         ApprovalState.REJECTED):
            raise JobStopped(JobStatus.QUEUED)
        return record

    def update_progress(self, values: Mapping[str, Any]) -> None:
        """Merge `values` into the job's `progress` under the fence (`STALE_WORKER` otherwise). The context keeps
        the stored progress, so outputs confirmed earlier in the same attempt are kept."""
        progress = {**(self.record.progress or {}), **values}
        self.record = replace(self.record, progress=self.runtime.stores.jobs.save_progress(self.fence,
                                                                                           progress).progress)

    def await_call(self, operation: Callable[[CallGate], T], *, deadline_seconds: float) -> T:
        """`operation(gate)` in its own thread, waited for under the job's control (module doc)."""
        outcome: dict[str, Any] = {}
        finished = threading.Event()
        gate = CallGate()

        def call() -> None:
            try:
                outcome["value"] = operation(gate)
            except BaseException as error:  # noqa: BLE001 - handed to the waiting job
                outcome["error"] = error
            finally:
                finished.set()

        threading.Thread(target=call, name=f"call-{self.record.job_id}", daemon=True).start()
        queued_at, poll = time.monotonic(), self.runtime.settings.control_poll_seconds
        try:
            while not finished.wait(poll):
                self.runtime.stores.jobs.renew(self.fence, self.runtime.settings.lease_ttl)  # `STALE_WORKER` if lost
                self.document()  # `cancelled` when deleted
                started = gate.sent_at if gate.sent_at is not None else queued_at
                if time.monotonic() - started >= deadline_seconds:
                    raise CallNotSent() if gate.withdraw() else CallTimedOut()
        except BaseException:
            gate.withdraw()  # a call still waiting for its turn never goes out
            raise
        if "error" in outcome:
            raise outcome["error"]
        return outcome["value"]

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
