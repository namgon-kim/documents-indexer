"""Ingestion control (contract 3.14; group 1 I-11) and the approval hook (3.13, I-03 step 4).

Judgment order of a control request: `access.check_change_request` (not visible → `DOCUMENT_NOT_FOUND`;
approval `pending`/`rejected` and pause/resume/retry → `SECURITY_APPROVAL_REQUIRED`), then the accepting states
of the 3.14 table (`CONTROL_NOT_ALLOWED`). Every request is recorded as a `DocumentChangeEvent`, refused ones
too. A request locks the document and processing rows first (`lock_for_change`), so concurrent requests and
worker writes of the document wait and the request acts on the state it judged; user transitions are `exact`
(already being in the target phase is no success). Accepted requests change the document and its jobs and
record their event in one transaction; a refused
request's event is written on its own after the rolled-back attempt:

While a worker holds a job of the document, only `cancel`, `pause` and `resume` are taken (3.16); work that is only waiting
may be replaced by a new request (`replace_waiting`).

- `cancel` = deletion (4.6): `deleted_at`, phase `deleting`, every unfinished job of the document and below it
  cancelled (running leases revoked: their late results are `STALE_WORKER`), then the `delete_document` job.
- `pause`: `pause` set, waiting jobs `paused`; a running job stops at its next checkpoint.
- `resume`: `pause` cleared, `paused` jobs `queued`.
- `retry`: `failed` → `inspecting` with a new `inspect` job; stored outputs of the earlier run stay reusable.

`on_assessed`, `on_approved` and `on_rejected` are `SecurityService`'s hooks: each runs in the transaction that
changes the approval state and moves the document into or out of the approval wait (`pipeline.follow_approval`).
Jobs themselves need no change: the lease restriction keeps them from being claimed until the decision.
"""
from collections.abc import Callable, Sequence
from typing import Any

from indexer.access import (
    ChangeAction,
    DocumentFacts,
    build_status_view,
    check_change_request,
    not_found_error,
)
from indexer.contract.access import DocumentStatusView, ReprocessStatus
from indexer.contract.common import DataPolicy, DocumentId, RequestContext
from indexer.contract.documents import PageOcr, SourceReading, SourceReadingChange
from indexer.contract.errors import Error, make_error
from indexer.contract.ingestion import (
    DocumentControlAction,
    DocumentSecurityState,
    ProcessingPause,
    ProcessingPhase,
)
from indexer.contract.jobs import (
    DocumentChangeEvent,
    JobKind,
    JobStatus,
    ReprocessRequest,
    ReprocessRequester,
)
from indexer.contract.review import (
    Override,
    OverrideTarget,
    RefinementSelection,
    ReviewStage,
    TypoState,
    TypoSuggestion,
)
from indexer.contract.values import CharSpan
from indexer.ingestion import page_ocr as page_ocr_setting
from indexer.ingestion import review_record
from indexer.ingestion.conversion import content_identity
from indexer.ingestion.errors import IngestionError, ingestion_error
from indexer.ingestion.review_record import ReviewRecord
from indexer.ingestion.routes.layout import parser_available
from indexer.ingestion.runtime import IngestionRuntime
from indexer.ingestion.scheduler.pipeline import (
    ACTIVE_PHASES,
    REJECTED,
    REPROCESSABLE,
    UNFINISHED,
    delete_document,
    follow_approval,
    replaced_extract,
    reprocess_extract,
    reprocess_status,
    requested_review,
    retry_inspect,
)
from indexer.ingestion.scheduler.reassess import skipped_reassessment
from indexer.ingestion.source_reading import apply_change
from indexer.ingestion.workers.layout_run import (
    OCR,
    PARSER,
    PROGRESS_KEY,
    Basis,
    extraction_progress,
    reading_summary,
    unprocessed_basis,
    unread_ranges,
    unread_readers,
)
from indexer.model_gateway.policy import combined_policy
from indexer.store.base import new_uuid7
from indexer.store.errors import StoreError, store_error
from indexer.store.jobs.interface import GATED_APPROVALS, JobRecord
from indexer.store.publication.interface import ABORTABLE

PAUSABLE = frozenset({ProcessingPhase.UPLOADED, ProcessingPhase.INSPECTING, ProcessingPhase.ASSESSING_SECURITY,
                      ProcessingPhase.EXTRACTING, ProcessingPhase.REFINING})
# Reprocessing starts after the first pass (3.12): from a published or held document.
_FIRST_PASS = frozenset({ProcessingPhase.UPLOADED, ProcessingPhase.INSPECTING,
                         ProcessingPhase.EXTRACTING})
# `resume` only takes a pause back: a job still finishing its call under that pause goes on
_WHILE_RUNNING = frozenset({DocumentControlAction.CANCEL, DocumentControlAction.PAUSE, DocumentControlAction.RESUME})
SUPERSEDED = "superseded"  # `cancel_reason` of waiting work a new request replaced
_WAITING = UNFINISHED


def _held(job: JobRecord, now) -> bool:
    lease = job.job.lease
    return job.status == JobStatus.LEASED and lease is not None and lease.expires_at > now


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
        view = None
        if facts is not None:
            jobs = self.runtime.stores.jobs.list_for_document(document_id)
            view = build_status_view(context, facts, extraction=extraction_progress(jobs),
                                     reprocess=reprocess_status(jobs, facts.document.security.approval_state),
                                     reading=self.reading(facts, jobs))
        if view is None:
            raise IngestionError(not_found_error())
        return view

    def unprocessed_unavailable(self, facts: DocumentFacts, jobs, requested: DataPolicy | None = None) -> str | None:
        """Why the unprocessed ranges of the document cannot be reprocessed now (3.12 `scope = unprocessed`), None
        when they can: nothing reusable from the extraction that made the active generation, nothing left unread, or no
        parser the document's data policy (combined with the requester's) lets it use. Never decided by whether
        external transfer is denied, but by whether a parser that satisfies the policy exists."""
        basis = unprocessed_basis(jobs, facts.active_generation, content_identity(facts.document))
        if not isinstance(basis, Basis):
            return basis
        unread, readable = unread_ranges(basis.state)
        if unread == 0:
            return "읽지 못했거나 읽지 않은 범위가 없습니다."
        if readable == 0:
            return "남은 범위는 원본에서 꺼낼 수 없는 그림뿐이라 다시 읽을 수 없습니다."
        document = facts.document
        if requested is not None:
            document = document.model_copy(update={"data_policy": combined_policy(document.data_policy, requested)})
        # each unread unit is read by its own reader (pages by the parser, images by the OCR model): there has to be a
        # usable one for something that is left to read
        readers = unread_readers(basis.state)
        if not any(parser_available(self.runtime.gateway, document, ocr=reader == OCR) for reader in readers):
            missing = ("이미지 분석 모델이" if readers == {OCR} else "문서 분석 모델이" if readers == {PARSER}
                       else "문서 분석 모델과 이미지 분석 모델이")
            return f"문서의 데이터 정책을 만족하면서 지금 쓸 수 있는 {missing} 없습니다."
        return None

    def reading(self, facts: DocumentFacts, jobs):
        """`DocumentStatusView.reading` with whether the unprocessed ranges can be reprocessed (and why not)."""
        summary = reading_summary(jobs, facts.active_generation)
        if summary is None or facts.active_generation is None:
            return summary
        return summary.model_copy(update={"reprocess_unavailable": self.unprocessed_unavailable(facts, jobs)}
                                  if summary.unprocessed else {})

    def reprocess_status(self, facts: DocumentFacts) -> ReprocessStatus | None:
        """The latest reprocess of the document, apart from its active generation (`DocumentStatusView.reprocess`)."""
        return reprocess_status(self.runtime.stores.jobs.list_for_document(facts.document_id),
                                facts.document.security.approval_state)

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

    def _control(self, context: RequestContext, document_id: DocumentId, action: ChangeAction,
                 apply: Callable[[DocumentFacts, str], Any],
                 rule: Callable[[DocumentFacts], Error | None] | None = None) -> Any:
        """Judge (`check_change_request`, then `rule`: the 3.14 phase table by default), apply and record the
        request in one transaction; a refused request is recorded on its own. Returns what `apply` returned."""
        stores = self.runtime.stores
        event_id = new_uuid7()
        error: Error | None = None
        result = None
        rule = rule or (lambda facts: self._phase_rule(action, facts))
        try:
            with stores.db.transaction():
                stores.documents.lock_for_change(document_id)  # decide and act on the same state
                facts = self.facts(document_id)
                if facts is None:
                    raise IngestionError(not_found_error())
                error = check_change_request(context, action, facts)
                if error is None and action not in _WHILE_RUNNING and self._working(document_id):
                    error = _not_allowed()
                error = error or rule(facts)
                if error is None:
                    result = apply(facts, event_id)
                    self._record(document_id, action, context, event_id, None)  # with the change it records
        except StoreError as store_error:  # the state moved under the request (e.g. deleted meanwhile): rolled back
            if store_error.code not in {"PHASE_MISMATCH", "DOCUMENT_NOT_FOUND"}:
                raise
            error = _not_allowed() if store_error.code == "PHASE_MISMATCH" else not_found_error()
        if error is not None:  # the refused request is recorded on its own
            if error.code != "DOCUMENT_NOT_FOUND" or stores.documents.get_document(document_id) is not None:
                self._record(document_id, action, context, event_id, error)
            raise IngestionError(error)
        return result

    def _controlled(self, context: RequestContext, document_id: DocumentId, action: DocumentControlAction,
                    apply: Callable[[DocumentFacts, str], None]) -> DocumentStatusView | None:
        self._control(context, document_id, action, apply)
        if action == DocumentControlAction.CANCEL:
            return None  # deleted: not visible through the progress-status path any more (202)
        return self.status(context, document_id)

    def _record(self, document_id: DocumentId, action: ChangeAction, context: RequestContext,
                event_id: str, error: Error | None) -> None:
        values = {"event_id": event_id, "document_id": document_id, "action": action,
                  "requested_by": context.actor, "requested_at": self.runtime.clock(), "accepted": error is None}
        if error is not None:
            values["error"] = error
        self.runtime.stores.documents.record_change(DocumentChangeEvent(**values))

    def _replace_waiting(self, facts: DocumentFacts, event_id: str, request: dict[str, Any], data_policy: DataPolicy,
                         actor: Any, *, source_reading: dict | None, page_ocr: dict | None,
                         declared: tuple[list, list]) -> JobRecord:
        """Put a re-read in the place of the document's waiting work (3.16). It discards the jobs that would make what
        it makes again (`extract`, `publish`; an `inspect` stays), takes over their data policy (the stricter wins),
        the declarations it does not itself give and the units they already read. All of them or none: a job a worker
        claimed meanwhile rolls the request back."""
        stores, document_id = self.runtime.stores, facts.document_id
        jobs = stores.jobs.list_for_document(document_id)
        replaced = [job for job in jobs if job.status in _WAITING
                    and job.job.job_kind not in (JobKind.INSPECT, JobKind.DELETE_DOCUMENT)]
        takeover, refine = None, None
        for job in replaced:  # in creation order: the latest wins
            refine = job.payload.get("refine", refine)
            if found := job.payload.get("data_policy"):
                data_policy = combined_policy(DataPolicy.model_validate(found), data_policy)
            if source_reading is None and "source_reading" in job.payload:
                source_reading = job.payload["source_reading"]
            if page_ocr is None and "page_ocr" in job.payload:
                page_ocr = {name: job.payload[name] for name in ("page_ocr", "page_ocr_requested")
                            if name in job.payload}
            if job.job.job_kind == JobKind.EXTRACT:
                takeover = job.job_id if PROGRESS_KEY in (job.progress or {}) else job.payload.get("takeover", takeover)
        discarded = stores.jobs.discard_waiting([job.job_id for job in replaced], {"cancel_reason": SUPERSEDED})
        if discarded != len(replaced):
            raise store_error("PHASE_MISMATCH", "a waiting job started meanwhile")
        generations = {job.job.expected_generation for job in replaced if job.job.job_kind == JobKind.PUBLISH}
        for manifest in stores.publication.list_for_document(document_id):
            if manifest.generation in generations and manifest.status in ABORTABLE:
                stores.publication.discard(manifest.publication_id)
        if facts.processing.phase in REPROCESSABLE:
            return stores.jobs.enqueue(reprocess_extract(
                document_id, event_id, request, data_policy, actor.to_contract(), source_reading=source_reading,
                page_ocr=page_ocr, takeover=takeover, refine=refine))
        # first pass: nothing is published, so what the request declares is the document's from here (like `retry`)
        settled, settled_ocr = declared
        if settled:
            stores.documents.set_source_reading(document_id, settled[0])
        if settled_ocr:
            stores.documents.set_page_ocr(document_id, settled_ocr[0][0])
        inspecting = next((job for job in jobs if job.job.job_kind == JobKind.INSPECT and job.status in _WAITING), None)
        if inspecting is not None and (found := inspecting.payload.get("data_policy")):
            data_policy = combined_policy(DataPolicy.model_validate(found), data_policy)
        payload = {"data_policy": data_policy.to_contract(), **(page_ocr or {}),
                   **({"takeover": takeover} if takeover else {}), **({"refine": refine} if refine else {})}
        if inspecting is not None:  # its extraction is not queued yet: the inspection hands the policy on
            stores.jobs.update_waiting_payload(inspecting.job_id, {**inspecting.payload, **payload})
            return stores.jobs.get(inspecting.job_id)
        return stores.jobs.enqueue(replaced_extract(document_id, event_id, payload))

    def _working(self, document_id: DocumentId) -> bool:
        """Whether a worker holds a job of the document now (3.16 "처리 중"): leased, its lease not expired."""
        return any(_held(job, self.runtime.clock())
                   for job in self.runtime.stores.jobs.list_for_document(document_id))

    def cancel(self, context: RequestContext, document_id: DocumentId) -> None:
        stores = self.runtime.stores

        def apply(facts: DocumentFacts, event_id: str) -> None:
            stores.documents.mark_deleted(document_id, context.actor)
            stores.documents.transition(document_id, ProcessingPhase.DELETING, expected=ACTIVE_PHASES, exact=True)
            stores.jobs.cancel_document(document_id)
            stores.jobs.enqueue(delete_document(document_id))

        self._controlled(context, document_id, DocumentControlAction.CANCEL, apply)

    def pause(self, context: RequestContext, document_id: DocumentId) -> DocumentStatusView:
        stores = self.runtime.stores

        def apply(facts: DocumentFacts, event_id: str) -> None:
            if facts.processing.pause is None:
                stores.documents.set_pause(document_id, ProcessingPause(requested_by=context.actor,
                                                                        requested_at=self.runtime.clock()))
            stores.jobs.pause_document(document_id)

        return self._controlled(context, document_id, DocumentControlAction.PAUSE, apply)

    def resume(self, context: RequestContext, document_id: DocumentId) -> DocumentStatusView:
        stores = self.runtime.stores

        def apply(facts: DocumentFacts, event_id: str) -> None:
            stores.documents.set_pause(document_id, None)
            stores.jobs.resume_document(document_id)

        return self._controlled(context, document_id, DocumentControlAction.RESUME, apply)

    def retry(self, context: RequestContext, document_id: DocumentId,
              source_reading: SourceReadingChange | dict | None = None,
              page_ocr: PageOcr | dict | str | None = None) -> DocumentStatusView:
        """Retry a failed document from its inspection. `source_reading` (contract 2.4): a change to how the source
        is read — a field left out keeps, `auto` takes a declaration back — set before the retry, so a document that
        failed because its encoding, delimiter or structure could not be decided can be read again as the person
        says. A failed document has no published generation to keep: the declaration is the document's from here. The same
        holds for `page_ocr` (2.4), the OCR of the page reading, which must be one the parser can take."""
        stores = self.runtime.stores
        settled: list[SourceReading | None] = []
        settled_ocr: list[PageOcr | None] = []

        def rule(facts: DocumentFacts) -> Error | None:
            refused = self._phase_rule(DocumentControlAction.RETRY, facts)
            if refused is not None:
                return refused
            try:
                if source_reading is not None:
                    settled[:] = [apply_change(facts.document.source_reading, source_reading, facts.document.format)]
                # what is in force is checked whether or not the request changes it (the operator default or an
                # earlier declaration may be one the parser cannot take now): the reason is told here, not by a
                # job that fails later
                value, asked = page_ocr_setting.settle(facts.document.page_ocr, page_ocr, facts.document.format)
                self._check_page_ocr(facts.document, value, asked, None)
                if page_ocr is not None:
                    settled_ocr[:] = [value]
            except IngestionError as error:
                return error.error
            return None

        def apply(facts: DocumentFacts, event_id: str) -> None:
            if settled:
                stores.documents.set_source_reading(document_id, settled[0])
            if settled_ocr:
                stores.documents.set_page_ocr(document_id, settled_ocr[0])
            stores.documents.transition(document_id, ProcessingPhase.INSPECTING, expected={ProcessingPhase.FAILED},
                                        exact=True)
            stores.jobs.enqueue(retry_inspect(document_id, event_id))

        self._control(context, document_id, DocumentControlAction.RETRY, apply, rule)
        return self.status(context, document_id)

    # --- review (3.16) ---

    def review_record(self, document_id: DocumentId) -> tuple[int, ReviewRecord] | None:
        """The active generation and what is kept beside it for review; None without either."""
        state = self.runtime.stores.publication.generation_state(document_id)
        if state is None or state.active_generation is None:
            return None
        record = review_record.load(self.runtime.stores.objects, document_id, state.active_generation)
        return None if record is None else (state.active_generation, record)

    def refinement(self, context: RequestContext, document_id: DocumentId) -> dict[str, Any]:
        """What the active generation's review holds (3.16 `RefinementStageState`)."""
        view = self.status(context, document_id)  # `DOCUMENT_NOT_FOUND` as the progress-status path says
        document = self.facts(view.document_id).document
        found = self.review_record(document_id)
        jobs = self.runtime.stores.jobs.list_for_document(document_id)
        return {"selection": (document.refinement or RefinementSelection(a=False, b=False)).to_contract(),
                "generation": found[0] if found else None,
                "waiting": any(job.job.job_kind == JobKind.REFINE_REGION and job.status in UNFINISHED for job in jobs),
                "stages": [state.to_contract() for state in review_record.stage_states(found[1])] if found else []}

    def refine(self, context: RequestContext, document_id: DocumentId, *, stages: Sequence[str],
               confirm_rerun_b: bool = False) -> dict[str, Any]:
        """Run the chosen stages on the document (3.16): merged into an extraction that waits, otherwise a review of
        the latest generation in the place of the waiting review and publication."""
        chosen = {ReviewStage(stage) for stage in stages}

        def rule(facts: DocumentFacts) -> Error | None:
            if not chosen:
                return ingestion_error("INVALID_REQUEST", "실행할 단계를 골라 주세요.")
            if facts.document.security.approval_state in GATED_APPROVALS:
                return ingestion_error("SECURITY_APPROVAL_REQUIRED", "승인을 기다리거나 거부된 문서입니다.")
            found = self.review_record(document_id)
            if found is None or facts.processing.phase not in REPROCESSABLE:
                return _not_allowed()
            done = found[1].stages
            if ReviewStage.A in chosen and done == [ReviewStage.B] and not confirm_rerun_b:
                return ingestion_error("CONTROL_NOT_ALLOWED",
                                       "품질 개선만 한 문서입니다. 자동 교정을 하면 품질 개선을 다시 판정합니다.")
            return None

        def apply(facts: DocumentFacts, event_id: str) -> dict[str, Any]:
            done = self.review_record(document_id)[1].stages
            wanted = chosen | ({ReviewStage.B} if ReviewStage.A in chosen and ReviewStage.B in done else set())
            return self._queue_review(context, document_id, event_id, wanted)

        return self._control(context, document_id, "reprocess", apply, rule)

    def _queue_review(self, context: RequestContext, document_id: DocumentId, event_id: str,
                      wanted: set[ReviewStage], choose: Callable[[], None] | None = None
                      ) -> dict[str, Any]:
        """A review in the place of the document's waiting review and publication (3.16); merged into an extraction
        that waits. `choose` records the person's choices the review applies."""
        stores = self.runtime.stores
        jobs = stores.jobs.list_for_document(document_id)
        waiting = [job for job in jobs if job.status in _WAITING and job.job.job_kind != JobKind.DELETE_DOCUMENT]
        for job in waiting:
            earlier = job.payload.get("refine") or {}
            wanted = wanted | {ReviewStage(stage) for stage, on in earlier.items() if on}
        selection = {stage.value: stage in wanted for stage in ReviewStage}
        extracting = next((job for job in waiting if job.job.job_kind == JobKind.EXTRACT), None)
        replaced = [] if extracting else [job for job in waiting
                                          if job.job.job_kind in (JobKind.PUBLISH, JobKind.REFINE_REGION)]
        state = stores.publication.generation_state(document_id)
        base, pending, takeover = state.active_generation, None, None
        data_policy, carried = context.data_policy, {}
        for job in [*replaced, *([extracting] if extracting else [])]:
            if found := job.payload.get("data_policy"):  # the stricter wins (1.7)
                data_policy = combined_policy(DataPolicy.model_validate(found), data_policy)
        for job in replaced:  # the latest wins: what waits to be published is what the review reads
            carried |= {key: job.payload[key] for key in ("reprocess", "source_reading", "page_ocr",
                                                          "page_ocr_requested") if key in job.payload}
            if job.job.job_kind == JobKind.REFINE_REGION:
                takeover = job.job_id if job.progress else job.payload.get("takeover")
            if job.job.job_kind == JobKind.PUBLISH:
                base = job.job.expected_generation
                pending = {key: value for key, value in job.payload.items() if key != "refine"}
            else:
                base, pending = job.payload["base_generation"], job.payload.get("publish")
        if stores.jobs.discard_waiting([job.job_id for job in replaced],
                                       {"cancel_reason": SUPERSEDED}) != len(replaced):
            raise store_error("PHASE_MISMATCH", "a waiting job started meanwhile")
        generations = {job.job.expected_generation for job in replaced if job.job.job_kind == JobKind.PUBLISH}
        for manifest in stores.publication.list_for_document(document_id):
            if manifest.generation in generations and manifest.status in ABORTABLE:
                stores.publication.discard(manifest.publication_id)
        if choose is None and wanted:
            stores.documents.set_refinement(document_id, RefinementSelection.model_validate(selection))
        if extracting is not None:  # its generation is reviewed when it is built
            stores.jobs.update_waiting_payload(extracting.job_id, {
                **extracting.payload, "refine": selection, "data_policy": data_policy.to_contract()})
            result = {"accepted": True, "merged_into": extracting.job_id}
        else:
            result = None
        payload = {"refine": selection, "base_generation": base, "reprocess": {"reason": "user_request"}, **carried,
                   "data_policy": data_policy.to_contract(), **({"takeover": takeover} if takeover else {}),
                   **({"publish": pending} if pending else {})}
        if result is None:
            job = stores.jobs.enqueue(requested_review(document_id, event_id, payload))
            result = {"accepted": True, "job_ids": [job.job_id]}
        if choose is not None:  # last: choices are written only when the request stands
            choose()
        return result

    def suggestions(self, context: RequestContext, document_id: DocumentId
                    ) -> tuple[int, list[TypoSuggestion], int] | None:
        """(active generation, the suggestions still to be chosen with their place in the element's text as it is now,
        how many accepted ones the generation does not hold yet), for a caller that has checked content access."""
        self.status(context, document_id)
        found = self.review_record(document_id)
        if found is None:
            return None
        generation, record = found
        choices = review_record.load_choices(self.runtime.stores.objects, document_id)
        applied = {item.override_id for item in record.overrides if item.application_state == "applied"}
        changes = [(item.target.element_id, item.target.range, item.value or "")
                   for item in record.overrides if item.override_id in applied]
        remaining = []
        for item in record.suggestions:
            if item.state != TypoState.OPEN or item.suggestion_id in choices.decided:
                continue
            mine = [(span, value) for element_id, span, value in changes if element_id == item.element_id]
            if any(span.start < item.range.end and item.range.start < span.end for span, _ in mine):
                continue  # its words were changed by another choice
            shift = sum(len(value) - (span.end - span.start) for span, value in mine if span.end <= item.range.start)
            remaining.append(item.model_copy(update={"range": CharSpan(start=item.range.start + shift,
                                                                       end=item.range.end + shift)}))
        return generation, remaining, sum(item.override_id not in applied for item in choices.overrides)

    def decide_suggestions(self, context: RequestContext, document_id: DocumentId, *, accept: Sequence[str],
                           reject: Sequence[str]) -> dict[str, Any]:
        """The person's choice (3.16): accepted suggestions become overrides (3.11) and a new generation."""
        accepted, rejected = set(accept), set(reject)

        def rule(facts: DocumentFacts) -> Error | None:
            if facts.document.security.approval_state in GATED_APPROVALS:
                return ingestion_error("SECURITY_APPROVAL_REQUIRED", "승인을 기다리거나 거부된 문서입니다.")
            found = self.review_record(document_id)
            if found is None or facts.processing.phase not in REPROCESSABLE:
                return _not_allowed()
            decided = review_record.load_choices(self.runtime.stores.objects, document_id).decided
            open_ids = {item.suggestion_id for item in found[1].suggestions
                        if item.state == TypoState.OPEN and item.suggestion_id not in decided}
            if not accepted | rejected or accepted & rejected or not accepted | rejected <= open_ids:
                return ingestion_error("INVALID_REQUEST", "고를 수 있는 추천이 아닙니다. 목록을 다시 불러와 주세요.")
            return None

        def decide() -> None:
            record = self.review_record(document_id)[1]
            objects = self.runtime.stores.objects
            choices = review_record.load_choices(objects, document_id)
            regions = {item.element_id: item.region_key for item in record.items}
            now = self.runtime.clock()
            for item in record.suggestions:
                if item.suggestion_id in rejected:
                    choices.decided[item.suggestion_id] = "rejected"
                elif item.suggestion_id in accepted:
                    choices.decided[item.suggestion_id] = "accepted"
                    choices.overrides.append(Override(
                        override_id=new_uuid7(), document_id=document_id,
                        region_key=regions.get(item.element_id, item.element_id), input_hash=item.input_hash,
                        target=OverrideTarget(element_id=item.element_id, range=item.range), operation="set",
                        value=item.after, created_by=context.actor, created_at=now, application_state="applied"))
            review_record.save_choices(objects, document_id, choices)

        def apply(facts: DocumentFacts, event_id: str) -> dict[str, Any]:
            if accepted:
                return self._queue_review(context, document_id, event_id, set(), decide)
            decide()
            return {"accepted": True}

        return self._control(context, document_id, "reprocess", apply, rule)

    # --- reprocess (3.12) ---

    def reprocess(self, context: RequestContext, document_id: DocumentId, *, reason: str,
                  region_ids: Sequence[str] | None = None, requested_route: str | None = None,
                  from_step: str | None = None, model_selection: dict | None = None,
                  source_reading: SourceReadingChange | dict | None = None,
                  page_ocr: PageOcr | dict | str | None = None,
                  scope: str | None = None) -> dict[str, Any]:
        """Accept a `ReprocessRequest` (3.12) as a new `extract` of the whole document into a new generation
        that the `publish` job publishes like the first pass; the active generation stays searchable meanwhile.

        Supported now: the whole document from `extract` (the default step). Region subsets, a requested route,
        another `from_step` and a reprocess-only model selection need the region store and step-wise reruns
        that do not exist yet: `CAPABILITY_UNAVAILABLE`, nothing enqueued. A document still in its first pass or
        with unfinished jobs is `CONTROL_NOT_ALLOWED`. A waiting request with the same target, reason, route,
        model selection and step is merged into (3.12): `{accepted, job_ids, merged_into}`; other waiting work is
        replaced (3.16). The requester's
        `data_policy` travels with the job (`payload.data_policy`; merged requests combine theirs) and every
        model call of the reprocess (extract, assessment, embedding) uses it with the document's own policy."""
        scope = None if scope == "all" else scope  # the default: one request, one merge key
        request = ReprocessRequest(document_id=document_id, region_ids=list(region_ids) if region_ids else None,
                                   reason=reason, requested_by=ReprocessRequester(actor=context.actor),
                                   data_policy=context.data_policy, requested_route=requested_route,
                                   from_step=from_step, model_selection=model_selection or None,
                                   source_reading=source_reading or None, page_ocr=page_ocr or None, scope=scope)
        # `assess_security` (3.12): the extraction judges the document version again (3.13 #51)
        steps = (None, "extract", "assess_security")
        if scope == "unprocessed":
            unsupported = (make_error("INVALID_REQUEST", "미처리 범위 재처리는 영역·경로·단계·모델 지정과 함께 쓸 수 없습니다.")
                           if request.region_ids or request.requested_route or request.model_selection
                           or request.from_step or request.source_reading or request.page_ocr else None)
        elif request.region_ids or request.requested_route or request.model_selection or (
                request.from_step not in steps):
            unsupported = make_error("CAPABILITY_UNAVAILABLE",
                                     "영역 단위·경로 지정·단계 지정·모델 지정 재처리는 아직 지원하지 않습니다.")
        else:
            unsupported = None
        if request.page_ocr is not None and request.from_step not in (None, "extract", "assess_security"):
            unsupported = make_error("INVALID_REQUEST", "page_ocr는 추출 단계부터 다시 읽는 재처리에서만 바꿀 수 있습니다.")
        key = request.model_dump(mode="json", include={"region_ids", "reason", "requested_route", "model_selection",
                                                       "from_step", "source_reading", "page_ocr", "scope"},
                                 exclude_none=True)
        settled: list[SourceReading | None] = []  # the declaration the document has once this reprocess is published
        settled_ocr: list[tuple[PageOcr | None, PageOcr | None]] = []  # the same for `page_ocr`, with what was asked
        stores = self.runtime.stores
        merged: list[str] = []

        def rule(facts: DocumentFacts) -> Error | None:
            if unsupported is not None:
                return unsupported
            if facts.processing.phase not in REPROCESSABLE:
                # the first pass may be changed while it only waits (3.16); there is no active generation to reuse
                waiting_first = facts.processing.phase in _FIRST_PASS and scope is None and any(
                    job.status in _WAITING for job in stores.jobs.list_for_document(document_id))
                if not waiting_first:
                    return _not_allowed()
            if scope == "unprocessed":
                reason = self.unprocessed_unavailable(facts, stores.jobs.list_for_document(document_id),
                                                      request.data_policy)
                if reason is not None:
                    return make_error("CAPABILITY_UNAVAILABLE", f"미처리 범위를 다시 처리할 수 없습니다: {reason}")
            if request.source_reading is not None:
                try:
                    settled[:] = [apply_change(facts.document.source_reading, request.source_reading,
                                               facts.document.format)]
                except IngestionError as error:
                    return error.error
            if scope != "unprocessed":  # that reads under the stored plan's setting, not under today's default
                try:  # what is in force is checked whether or not this request changes it (see `retry`)
                    value, asked = page_ocr_setting.settle(facts.document.page_ocr, request.page_ocr,
                                                           facts.document.format)
                    self._check_page_ocr(facts.document, value, asked, request.data_policy)
                except IngestionError as error:
                    return error.error
                if request.page_ocr is not None:
                    settled_ocr[:] = [(value, asked)]
            waiting = [job for job in stores.jobs.list_for_document(document_id)
                       if job.job.job_kind == JobKind.EXTRACT and job.status in (JobStatus.QUEUED, JobStatus.RETRY_WAIT)
                       and job.payload.get("reprocess") == key]
            if waiting:
                merged.append(waiting[0].job_id)
            return None

        def apply(facts: DocumentFacts, event_id: str) -> dict[str, Any]:
            others = [job for job in stores.jobs.list_for_document(document_id)
                      if job.status in _WAITING and job.job_id not in merged]
            if merged and not others:
                # The merged job runs under the combined policy of every request it serves (1.7: the more
                # restrictive wins), so a request that denies external transfer is never lost in a merge.
                waiting = stores.jobs.get(merged[0])
                policy = combined_policy(DataPolicy.model_validate(waiting.payload["data_policy"]),
                                         request.data_policy) if waiting.payload.get("data_policy") \
                    else request.data_policy
                if stores.jobs.update_waiting_payload(
                        merged[0], {**waiting.payload, "data_policy": policy.to_contract()}) is not None:
                    return {"accepted": True, "job_ids": [merged[0]], "merged_into": merged[0]}
                # A worker took the job between the check and the merge: refused rather than run beside it.
                raise store_error("PHASE_MISMATCH", "the waiting reprocess started meanwhile")
            record = self._replace_waiting(
                facts, event_id, key, request.data_policy, context.actor,
                source_reading=(settled[0].to_contract() if settled[0] else {}) if settled else None,
                page_ocr=page_ocr_setting.payload_of(*settled_ocr[0]) if settled_ocr else None,
                declared=(settled, settled_ocr))
            return {"accepted": True, "job_ids": [record.job_id]}

        return self._control(context, document_id, "reprocess", apply, rule)

    def _check_page_ocr(self, document, declared: PageOcr | None, requested: PageOcr | None,
                        policy: DataPolicy | None) -> None:
        """Refuse, with the reason, a page OCR the parser the document would use now cannot take (2.4), as it
        stands once the change is published (`declared`), under the requester's policy combined with the document's."""
        if policy is not None:
            document = document.model_copy(update={"data_policy": combined_policy(document.data_policy, policy)})
        gateway = self.runtime.gateway
        page_ocr_setting.check(gateway, document, page_ocr_setting.resolve(
            document.format, requested=requested, document=declared,
            operator=page_ocr_setting.operator_default(gateway)))

    def reassess_skipped(self) -> list[str]:
        """3.13 방식 전환 (#51), `disabled` → `document`, run in the settings save's transaction: every document only
        the disabled mode handled (its latest record a skipped one) and reprocessable now gets a system reprocess
        from `assess_security` (`scheduler.reassess`); a document still processing is registered when that
        processing ends. Returns the enqueued job ids."""
        stores = self.runtime.stores
        enqueued = []
        with stores.db.transaction():
            mode = self.runtime.security.mode(lock=True)
            for document_id in self.runtime.security.skipped_documents():
                job = skipped_reassessment(self.runtime, document_id, mode)
                if job is not None:
                    enqueued.append(stores.jobs.enqueue(job).job_id)
        return enqueued

    # --- document attributes (10.2 tags, access tags; 4.9 변경 요청) ---

    def set_tags(self, context: RequestContext, document_id: DocumentId, tags: list[str]) -> list[str]:
        """General tags: no re-embedding, no change of the security or access state (10.2)."""
        def apply(facts: DocumentFacts, event_id: str) -> list[str]:
            return self.runtime.stores.documents.set_tags(document_id, tags, context.actor).document.tags

        return self._control(context, document_id, "set_tags", apply, lambda facts: None)

    def set_access_tags(self, context: RequestContext, document_id: DocumentId, access_tags: list[str]) -> list[str]:
        """Access tags: accepted only when the document is not processing (4.9 처리 중 접근 권한 변경,
        `check_change_request`); applied without re-embedding and enforced by the access judgment on the next
        request (the index holds no access attributes, plan P-12). No child index exists yet, so there is no
        child to propagate to."""
        def apply(facts: DocumentFacts, event_id: str) -> list[str]:
            return self.runtime.stores.documents.set_access_tags(document_id, access_tags,
                                                                 context.actor).document.access_tags

        return self._control(context, document_id, "set_access_tags", apply, lambda facts: None)

    # --- approval hooks (3.13 승인 → 멈춘 단계부터 재개) ---

    def on_assessed(self, document_id: DocumentId, state: DocumentSecurityState) -> None:
        """Runs inside the transaction that records an assessment: a judgment that needs approval blocks the first
        pass from here on, whatever becomes of the job that made it."""
        follow_approval(self.runtime.stores, document_id)

    def on_rejected(self, document_id: DocumentId, state: DocumentSecurityState) -> None:
        """Runs inside the rejection's transaction: a reprocess held for this decision (its `publish` waiting
        for approval, 3.12) will never run, so its unfinished jobs end `cancelled` and its state reads
        `rejected` (`reprocess_status`, read from the reason recorded on the jobs, not from the approval state
        that may change later); the active generation is left as it is. A first pass not published yet waits in
        `assessing_security` again (`follow_approval`)."""
        stores = self.runtime.stores
        held = [job.job_id for job in stores.jobs.list_for_document(document_id)
                if job.payload.get("reprocess") is not None and job.status in _WAITING]
        if held:
            stores.jobs.cancel_jobs(held, {"cancel_reason": REJECTED})  # why they ended, kept on the jobs
            stores.documents.append_event(document_id, "document.reprocess", {"state": "rejected", "job_id": held[-1]})
        follow_approval(stores, document_id)

    def on_approved(self, document_id: DocumentId, state: DocumentSecurityState) -> None:
        """Runs inside the decision's transaction (`SecurityService.decide`): a first pass waiting in
        `assessing_security` moves on — its waiting job is leased again."""
        follow_approval(self.runtime.stores, document_id)
