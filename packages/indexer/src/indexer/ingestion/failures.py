"""Signals a job handler raises; the worker loop (`scheduler.runner`) turns them into job and document states."""
from indexer.contract.errors import Error
from indexer.contract.ingestion import FailureReason, UserAction
from indexer.contract.jobs import JobStatus


class JobStopped(Exception):
    """Stop at a checkpoint; the runner parks the job with `status` (`paused`, `cancelled` or `queued`)."""

    def __init__(self, status: JobStatus):
        super().__init__(status.value)
        self.status = status


class DocumentFailed(Exception):
    """The document fails before its basic publication (3.1 `DocumentFailure`); the job fails permanently."""

    def __init__(self, reason: FailureReason, error: Error, user_action: UserAction):
        super().__init__(f"{reason}: {error.code}")
        self.reason, self.error, self.user_action = reason, error, user_action


class RetryLater(Exception):
    """A transient condition (a shared assessment still running, a provider error): retry with backoff."""

    def __init__(self, error: Error):
        super().__init__(error.code)
        self.error = error



class CallNotSent(Exception):
    """An external call that waited its whole deadline for its turn (the provider's concurrency cap) and was
    withdrawn before it went out: nothing reached the provider, so it may be sent again later."""


class CallTimedOut(Exception):
    """An external call ran past the deadline the job gave it (`JobContext.await_call`). The job no longer waits;
    the call may still run at the provider (a synchronous API cannot be told to stop) and its result is dropped."""
