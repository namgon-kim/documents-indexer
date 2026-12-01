"""Ingestion control (contract 3.14; group 1 I-11) and the approval hook (3.13, I-03 step 4).

Judgment order of a control request: `access.check_change_request` (not visible → `DOCUMENT_NOT_FOUND`;
approval `pending`/`rejected` and pause/resume/retry → `SECURITY_APPROVAL_REQUIRED`), then the accepting states
of the 3.14 table (`CONTROL_NOT_ALLOWED`). Every request is recorded as a `DocumentChangeEvent`, refused ones
too. A request locks the document and processing rows first (`lock_for_change`), so concurrent requests and
worker writes of the document wait and the request acts on the state it judged; user transitions are `exact`
(already being in the target phase is no success). Accepted requests change the document and its jobs and
record their event in one transaction; a refused
request's event is written on its own after the rolled-back attempt:

- `cancel` = deletion (4.6): `deleted_at`, phase `deleting`, every unfinished job of the document and below it
  cancelled (running leases revoked: their late results are `STALE_WORKER`), then the `delete_document` job.
- `pause`: `pause` set, waiting jobs `paused`; a running job stops at its next checkpoint.
- `resume`: `pause` cleared, `paused` jobs `queued`.
- `retry`: `failed` → `inspecting` with a new `inspect` job; stored outputs of the earlier run stay reusable.

`on_approved` is `SecurityService(on_approved=...)`: a document held in `assessing_security` continues with
`extract`, enqueued under the same key the assessment job would have used, so a decision that races the end of
the assessment still yields one job. Documents in other phases need nothing: their waiting jobs become leasable
again because the lease restriction is lifted.
"""
from collections.abc import Callable

from indexer.access import DocumentFacts, build_status_view, check_change_request, not_found_error
from indexer.contract.access import DocumentStatusView
from indexer.contract.common import DocumentId, RequestContext
from indexer.contract.errors import Error
from indexer.contract.ingestion import (
    DocumentControlAction,
    DocumentSecurityState,
    ProcessingPause,
    ProcessingPhase,
)
from indexer.contract.jobs import DocumentChangeEvent, JobKind, JobStatus
from indexer.ingestion.errors import IngestionError, ingestion_error
from indexer.ingestion.runtime import IngestionRuntime
from indexer.ingestion.scheduler.pipeline import ACTIVE_PHASES, delete_document, extract_after, retry_inspect
from indexer.store.base import new_uuid7
from indexer.store.errors import StoreError

PAUSABLE = frozenset({ProcessingPhase.UPLOADED, ProcessingPhase.INSPECTING, ProcessingPhase.ASSESSING_SECURITY,
                      ProcessingPhase.EXTRACTING, ProcessingPhase.REFINING})
_WAITING = frozenset({JobStatus.QUEUED, JobStatus.RETRY_WAIT, JobStatus.PAUSED, JobStatus.LEASED})


def _not_allowed() -> Error:
    return ingestion_error("CONTROL_NOT_ALLOWED", "현재 상태에서는 이 요청을 처리할 수 없습니다.")


class IngestionControl:
    def __init__(self, runtime: IngestionRuntime):
        self.runtime = runtime

    # --- facts and status ---

    def facts(self, document_id: DocumentId) -> DocumentFacts | None:
        stores = self.runtime.stores
        record = stores.documents.get_document(document_id)
        if record is None:
            return None
        generation = stores.publication.generation_state(document_id)
        return DocumentFacts(document=record.document, deleted_at=record.deleted_at,
                             processing=stores.documents.get_processing_state(document_id),
                             active_generation=generation.active_generation if generation else None,
                             job_statuses=tuple(job.status.value for job in
                                                stores.jobs.list_for_document(document_id)))

    def status(self, context: RequestContext, document_id: DocumentId) -> DocumentStatusView:
        """Progress-status path (4.9 관리 경로): `DOCUMENT_NOT_FOUND` when it does not allow the requester."""
        facts = self.facts(document_id)
        view = build_status_view(context, facts) if facts is not None else None
        if view is None:
            raise IngestionError(not_found_error())
        return view

    # --- control (3.14) ---

    def _phase_rule(self, action: DocumentControlAction, facts: DocumentFacts) -> Error | None:
        processing = facts.processing
        if action == DocumentControlAction.CANCEL:
            return None if processing.phase in ACTIVE_PHASES else _not_allowed()
        if action == DocumentControlAction.PAUSE:
            refinement_waiting = processing.phase == ProcessingPhase.BASIC_PUBLISHED and any(
                job.job.job_kind == JobKind.REFINE_REGION and job.status in _WAITING
                for job in self.runtime.stores.jobs.list_for_document(facts.document_id))
            return None if processing.phase in PAUSABLE or refinement_waiting else _not_allowed()
        if action == DocumentControlAction.RESUME:
            return None if processing.pause is not None else _not_allowed()
        return None if processing.phase == ProcessingPhase.FAILED else _not_allowed()

    def _control(self, context: RequestContext, document_id: DocumentId, action: DocumentControlAction,
                 apply: Callable[[DocumentFacts, str], None]) -> DocumentStatusView | None:
        stores = self.runtime.stores
        event_id = new_uuid7()
        error: Error | None = None
        try:
            with stores.db.transaction():
                stores.documents.lock_for_change(document_id)  # decide and act on the same state
                facts = self.facts(document_id)
                if facts is None:
                    raise IngestionError(not_found_error())
                error = check_change_request(context, action, facts) or self._phase_rule(action, facts)
                if error is None:
                    apply(facts, event_id)
                    self._record(document_id, action, context, event_id, None)  # with the change it records
        except StoreError as store_error:  # the state moved under the request (e.g. deleted meanwhile): rolled back
            if store_error.code not in {"PHASE_MISMATCH", "DOCUMENT_NOT_FOUND"}:
                raise
            error = _not_allowed() if store_error.code == "PHASE_MISMATCH" else not_found_error()
        if error is not None:  # the refused request is recorded on its own
            self._record(document_id, action, context, event_id, error)
            raise IngestionError(error)
        if action == DocumentControlAction.CANCEL:
            return None  # deleted: not visible through the progress-status path any more (202)
        return self.status(context, document_id)

    def _record(self, document_id: DocumentId, action: DocumentControlAction, context: RequestContext,
                event_id: str, error: Error | None) -> None:
        values = {"event_id": event_id, "document_id": document_id, "action": action,
                  "requested_by": context.actor, "requested_at": self.runtime.clock(), "accepted": error is None}
        if error is not None:
            values["error"] = error
        self.runtime.stores.documents.record_change(DocumentChangeEvent(**values))

    def cancel(self, context: RequestContext, document_id: DocumentId) -> None:
        stores = self.runtime.stores

        def apply(facts: DocumentFacts, event_id: str) -> None:
            stores.documents.mark_deleted(document_id, context.actor)
            stores.documents.transition(document_id, ProcessingPhase.DELETING, expected=ACTIVE_PHASES, exact=True)
            stores.jobs.cancel_document(document_id)
            stores.jobs.enqueue(delete_document(document_id))

        self._control(context, document_id, DocumentControlAction.CANCEL, apply)

    def pause(self, context: RequestContext, document_id: DocumentId) -> DocumentStatusView:
        stores = self.runtime.stores

        def apply(facts: DocumentFacts, event_id: str) -> None:
            if facts.processing.pause is None:
                stores.documents.set_pause(document_id, ProcessingPause(requested_by=context.actor,
                                                                        requested_at=self.runtime.clock()))
            stores.jobs.pause_document(document_id)

        return self._control(context, document_id, DocumentControlAction.PAUSE, apply)

    def resume(self, context: RequestContext, document_id: DocumentId) -> DocumentStatusView:
        stores = self.runtime.stores

        def apply(facts: DocumentFacts, event_id: str) -> None:
            stores.documents.set_pause(document_id, None)
            stores.jobs.resume_document(document_id)

        return self._control(context, document_id, DocumentControlAction.RESUME, apply)

    def retry(self, context: RequestContext, document_id: DocumentId) -> DocumentStatusView:
        stores = self.runtime.stores

        def apply(facts: DocumentFacts, event_id: str) -> None:
            stores.documents.transition(document_id, ProcessingPhase.INSPECTING, expected={ProcessingPhase.FAILED},
                                        exact=True)
            stores.jobs.enqueue(retry_inspect(document_id, event_id))

        return self._control(context, document_id, DocumentControlAction.RETRY, apply)

    # --- approval hook (3.13 승인 → 멈춘 단계부터 재개) ---

    def on_approved(self, document_id: DocumentId, state: DocumentSecurityState) -> None:
        """Runs inside the decision's transaction (`SecurityService.decide`)."""
        stores = self.runtime.stores
        with stores.db.transaction():
            processing = stores.documents.get_processing_state(document_id, lock=True)
            if processing is None or processing.phase != ProcessingPhase.ASSESSING_SECURITY:
                return
            assessments = [job for job in stores.jobs.list_for_document(document_id)
                           if job.job.job_kind == JobKind.ASSESS_SECURITY
                           and job.status not in (JobStatus.FAILED, JobStatus.CANCELLED)]
            if not assessments:
                return
            stores.documents.transition(document_id, ProcessingPhase.EXTRACTING,
                                        expected={ProcessingPhase.ASSESSING_SECURITY}, exact=True)
            stores.jobs.enqueue(extract_after(document_id, assessments[-1].job_id))
