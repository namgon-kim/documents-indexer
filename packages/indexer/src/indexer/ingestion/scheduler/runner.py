"""The worker loop: claim a job, run its handler, record the outcome (contract 3.12; plan 2.3 `ingest-worker`).

Outcomes
- handler returned: it completed the job itself (`JobContext.finish`).
- `JobStopped`: parked `paused`/`cancelled`/`queued` at the checkpoint; `paused` and `queued` follow the pause as
  it is at the park (a resume between the checkpoint and the park leaves the job `queued`).
- `DocumentFailed`: phase `failed` with its `DocumentFailure` and the job `failed`, in one transaction.
- `RetryLater`, a gateway error (`.error` with `retryable`) or any other exception: the job goes to
  `retry_wait` with backoff; once attempts are exhausted it fails, and a first-pass job fails the document
  (`provider_unavailable` for provider errors, `internal` otherwise).
- `STALE_WORKER`: the lease was revoked (cancel) or reclaimed (expiry); nothing more is written.
- `DOCUMENT_NOT_FOUND` from a store: the document was deleted meanwhile; the job is parked `cancelled` if the
  lease is still held (a cancel usually revoked it already).
"""
import logging
import threading
from collections.abc import Callable, Collection, Mapping

from indexer.contract.errors import Error
from indexer.contract.ingestion import (
    DocumentFailure,
    FailureReason,
    ProcessingPhase,
    UserAction,
)
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contracts import IndexerError
from indexer.failures import error_of
from indexer.ingestion.errors import refused_error
from indexer.ingestion.failures import DocumentFailed, JobStopped, RetryLater
from indexer.ingestion.runtime import IngestionRuntime
from indexer.ingestion.scheduler.pipeline import FAILABLE_PHASES, reprocess_status
from indexer.ingestion.workers import delete, extract, inspect, publish, refine
from indexer.ingestion.workers.context import JobContext
from indexer.ingestion.workers.datasets_cleanup import CLEANUP_INTERVAL, cleanup_datasets
from indexer.observability import log_context, log_event
from indexer.store.base import new_uuid7
from indexer.store.errors import StoreError
from indexer.store.jobs.interface import JobRecord

LOG = logging.getLogger("indexer.ingestion.worker")
Handler = Callable[[JobContext], None]

HANDLERS: dict[JobKind, Handler] = {
    JobKind.INSPECT: inspect.run,
    JobKind.EXTRACT: extract.run,
    JobKind.PUBLISH: publish.run,
    JobKind.REFINE_REGION: refine.run,
    JobKind.DELETE_DOCUMENT: delete.run,
}


def _brief(result) -> dict | None:
    """A job result for the log: counts, states and ids as they are, each list as its length (the results hold
    no document content)."""
    if not isinstance(result, Mapping):
        return None
    return {key: (f"[{len(value)}]" if isinstance(value, (list, tuple)) else value) for key, value in result.items()}


def _unexpected(error: BaseException) -> Error:
    """The error of an exception that carries none: what failed (`error_of`), and the exception's type."""
    return error_of(error, "처리 중 오류가 발생했습니다.").model_copy(update={"details": {"exception": type(error).__name__}})


class IngestWorker:
    def __init__(self, runtime: IngestionRuntime, *, owner: str | None = None,
                 kinds: Collection[JobKind] | None = None, handlers: Mapping[JobKind, Handler] | None = None):
        self.runtime = runtime
        self.owner = owner or f"ingest-worker:{new_uuid7()}"
        self.handlers = dict(HANDLERS if handlers is None else handlers)
        self.kinds = frozenset(kinds) if kinds is not None else frozenset(self.handlers)
        self.stopping = threading.Event()  # `run_forever`'s stop: a job waiting for an external call stops waiting

    def run_once(self) -> JobRecord | None:
        """Claim and run one job; None when nothing is eligible."""
        claimed = self.runtime.stores.jobs.claim(self.owner, self.runtime.settings.lease_ttl, self.kinds)
        if claimed is None:
            return None
        record, fence = claimed
        # every record the job's steps write carries the job and the document (plan F-11)
        with log_context(job_id=record.job_id, document_id=record.job.document_id):
            return self._run(record, fence)

    def _run(self, record: JobRecord, fence) -> JobRecord | None:
        ctx = JobContext(self.runtime, record, fence, self.owner, stopping=self.stopping)
        self._report_reprocess(record)
        job = record.job
        log_event(LOG, "job started", job_id=record.job_id, kind=job.job_kind.value, document_id=job.document_id,
                  attempt=job.attempt_count)
        try:
            with ctx.keep_alive():  # the lease is renewed for as long as the handler runs
                self.handlers[job.job_kind](ctx)
            done = self.runtime.stores.jobs.get(record.job_id)
            log_event(LOG, "job finished", job_id=record.job_id, kind=job.job_kind.value, document_id=job.document_id,
                      status=done.status.value if done else None,
                      result=_brief(done.result if done else None))
        except JobStopped as stop:
            log_event(LOG, "job stopped", job_id=record.job_id, kind=job.job_kind.value, document_id=job.document_id,
                      status=stop.status.value)
            status = stop.status
            self._quietly(lambda: self._park(ctx, status))
        except DocumentFailed as failed:
            self._fail(ctx, failed.error, retryable=False,
                       failure=DocumentFailure(reason=failed.reason, error=failed.error,
                                               user_action=failed.user_action))
        except RetryLater as retry:
            self._fail(ctx, retry.error, retryable=True, reason=FailureReason.PROVIDER_UNAVAILABLE)
        except StoreError as error:
            if error.code == "STALE_WORKER":
                log_event(LOG, "job lost its lease", job_id=record.job_id)
            elif error.code == "DOCUMENT_NOT_FOUND":
                self._quietly(lambda: self.runtime.stores.jobs.park(fence, JobStatus.CANCELLED))
            else:
                log_event(LOG, "job failed", logging.ERROR, exc_info=True, job_id=record.job_id)
                self._fail(ctx, error.error, retryable=True, reason=FailureReason.INTERNAL)
        except IndexerError as error:  # a leaf reader or parser adapter refused (e.g. a parser's HTTP error)
            retryable = error.retryable or error.status >= 500
            self._fail(ctx, refused_error(error.code, error.message, retryable=retryable), retryable=retryable,
                       reason=FailureReason.PROVIDER_UNAVAILABLE)
        except Exception as error:  # noqa: BLE001 - logged with its stack
            contract_error = getattr(error, "error", None)
            if isinstance(contract_error, Error):
                self._fail(ctx, contract_error, retryable=contract_error.retryable,
                           reason=FailureReason.PROVIDER_UNAVAILABLE)
            else:
                log_event(LOG, "job failed", logging.ERROR, exc_info=True, job_id=record.job_id)
                self._fail(ctx, _unexpected(error), retryable=True, reason=FailureReason.INTERNAL)
        self._report_reprocess(record)
        return self.runtime.stores.jobs.get(record.job_id)

    def _report_reprocess(self, record: JobRecord) -> None:
        """`document.reprocess` with the reprocess state after a step of one of its jobs (3.12, 10.3)."""
        if record.payload.get("reprocess") is None:
            return
        stores = self.runtime.stores
        try:
            found = stores.documents.get_document(record.job.document_id)
            if found is None or found.deleted_at is not None:
                return
            status = reprocess_status(stores.jobs.list_for_document(record.job.document_id),
                                      found.document.security.approval_state)
            if status is not None:
                stores.documents.append_event(record.job.document_id, "document.reprocess",
                                              {"state": status.state, "job_id": status.job_id})
        except StoreError:
            log_event(LOG, "reprocess progress was not reported", logging.ERROR, exc_info=True, job_id=record.job_id)

    def run_until_idle(self, max_jobs: int = 10_000) -> int:
        """Run jobs until none is eligible (tests and one-shot runs)."""
        count = 0
        while count < max_jobs and self.run_once() is not None:
            count += 1
        return count

    def run_forever(self, stop: threading.Event, idle_seconds: float = 1.0) -> None:
        self.stopping = stop
        last_cleanup = None
        while not stop.is_set():
            try:
                ran = self.run_once()
            except Exception:  # noqa: BLE001 - logged with its stack
                log_event(LOG, "worker loop error", logging.ERROR, exc_info=True)
                ran = None
            if ran is None:
                now = self.runtime.clock()
                if last_cleanup is None or now - last_cleanup >= CLEANUP_INTERVAL:
                    last_cleanup = now
                    try:
                        cleanup_datasets(self.runtime)  # datasets of abandoned attempts (table-datasets §10.4)
                    except Exception:  # noqa: BLE001 - logged with its stack
                        log_event(LOG, "dataset cleanup error", logging.ERROR, exc_info=True)
                stop.wait(idle_seconds)

    def _park(self, ctx: JobContext, status: JobStatus) -> None:
        """Park the job by the pause as it is when the job row is written: a resume (or pause) that landed after
        the checkpoint is not overwritten, since `set_pause` waits for the locked processing row."""
        stores = self.runtime.stores
        with stores.db.transaction():
            if status in (JobStatus.PAUSED, JobStatus.QUEUED):
                processing = stores.documents.get_processing_state(ctx.document_id, lock=True)
                paused = processing is not None and processing.pause is not None
                status = JobStatus.PAUSED if paused else JobStatus.QUEUED
            stores.jobs.park(ctx.fence, status)

    @staticmethod
    def _quietly(action: Callable[[], object]) -> None:
        try:
            action()
        except StoreError as error:
            if error.code != "STALE_WORKER":
                raise

    def _fail(self, ctx: JobContext, error: Error, *, retryable: bool,
              failure: DocumentFailure | None = None, reason: FailureReason = FailureReason.INTERNAL) -> None:
        stores, settings = self.runtime.stores, self.runtime.settings
        job = ctx.record.job
        exhausted = not retryable or settings.retry.next_available_at(job.attempt_count, self.runtime.clock()) is None
        if exhausted and failure is None:
            action = UserAction.CONTACT_OPERATOR
            failure = DocumentFailure(reason=reason, error=error, user_action=action)
        # Only the contract error is logged (code, category and its system message), never document content.
        log_event(LOG, "job failed or will be retried", logging.WARNING, job_id=ctx.record.job_id,
                  outcome="failed" if exhausted else "will retry", kind=job.job_kind.value,
                  document_id=job.document_id, attempt=job.attempt_count,
                  reason=(failure.reason if failure else reason).value, error_code=error.code,
                  category=error.category.value, error_message=error.message)
        processing = stores.documents.get_processing_state(ctx.document_id)

        def record() -> None:
            with ctx.ending(failed=True):  # a failure ends the job like a completion does (`JobContext.ending`)
                if (exhausted and job.job_kind != JobKind.DELETE_DOCUMENT and processing is not None
                        and processing.phase in FAILABLE_PHASES):
                    stores.documents.transition(ctx.document_id, ProcessingPhase.FAILED, expected=FAILABLE_PHASES,
                                                fence=ctx.fence, failure=failure)
                stores.jobs.fail(ctx.fence, error, retryable=retryable, policy=settings.retry)

        try:
            self._quietly(record)
        except StoreError as store_error:
            if store_error.code != "DOCUMENT_NOT_FOUND":
                raise
            self._quietly(lambda: stores.jobs.park(ctx.fence, JobStatus.CANCELLED))
