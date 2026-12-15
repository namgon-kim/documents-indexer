"""Contract 4.9 document access judgments (plan F-05). The only place access conditions are implemented.

Every function is pure: callers load the current values (contract 4.4 priority rule) into `DocumentFacts`
and the requester values fixed at request/run start into `RequestContext`. Storage and locking belong to
the callers (plan F-05: change requests are re-checked under the document lock).
"""
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from indexer.contract.access import (
    AccessFilter,
    AccessFilterRequested,
    DocumentFailureSummary,
    DocumentStatusView,
)
from indexer.contract.common import (
    AccessScope,
    DocumentId,
    Generation,
    Permission,
    RequestContext,
    permissions_for,
)
from indexer.contract.documents import Document
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.ingestion import (
    ApprovalState,
    DocumentControlAction,
    DocumentProcessingState,
    ProcessingPhase,
)


@dataclass(frozen=True)
class DocumentFacts:
    """Current values of one document that the judgments read.

    `deleted_at` is `DocumentGenerationState.deleted_at` (contract 4.1). `processing`, `active_generation`
    and `job_statuses` are needed only by the status view and the change-request rules.
    `job_statuses` are the `JobStatus` values (contract 3.12) of the document's ingestion jobs.
    """

    document: Document
    deleted_at: datetime | None = None
    processing: DocumentProcessingState | None = None
    active_generation: Generation | None = None
    job_statuses: tuple[str, ...] = ()

    @property
    def document_id(self) -> DocumentId:
        return self.document.document_id


# Errors (contract 1.8, 4.9 비노출, 3.15)

_NOT_FOUND_MESSAGES = {"document": "문서를 찾을 수 없습니다.", "evidence": "근거를 찾을 수 없습니다."}


def not_found_error(kind: Literal["document", "evidence"] = "document") -> Error:
    """The same code, message and (absent) details for a missing target and an inaccessible one."""
    code = "DOCUMENT_NOT_FOUND" if kind == "document" else "EVIDENCE_NOT_FOUND"
    return make_error(code, _NOT_FOUND_MESSAGES[kind])


def permission_denied_error() -> Error:
    """Only for a missing feature permission (contract 1.8), never for a per-document judgment."""
    return make_error("PERMISSION_DENIED", "이 기능을 사용할 권한이 없습니다.")


def _security_approval_required() -> Error:
    # Category from contract 3.15; the code→category registry is plan X-02.
    return make_error("SECURITY_APPROVAL_REQUIRED", "보안 승인 대기 또는 거부 상태의 문서는 취소만 요청할 수 있습니다.",
                      category=ErrorCategory.CONFLICT)


def _control_not_allowed() -> Error:
    return make_error("CONTROL_NOT_ALLOWED", "문서 처리가 끝난 뒤에 접근 권한을 변경할 수 있습니다.",
                      category=ErrorCategory.CONFLICT)


# Permissions (contract 1.7: computed by permissions_for only)


def has_permission(context: RequestContext, permission: Permission) -> bool:
    return permission in permissions_for(context.actor)


def _is_owner(context: RequestContext, document: Document) -> bool:
    return document.owner.user_id == context.actor.user_id


# Judgments 1-5 (contract 4.9)


def _not_deleted(facts: DocumentFacts) -> bool:  # judgment 1
    return facts.deleted_at is None


def _in_access_scope(scope: AccessScope, document: Document) -> bool:  # judgment 2, front-end scope
    if scope.collection_ids is not None and document.collection_id not in scope.collection_ids:
        return False
    if scope.document_ids is not None and document.document_id not in scope.document_ids:
        return False
    return scope.access_tags is None or bool(set(scope.access_tags) & set(document.access_tags))


def _in_requested_scope(requested: AccessFilterRequested | None, document: Document) -> bool:  # judgment 2
    if requested is None:
        return True
    if requested.collection_ids is not None and document.collection_id not in requested.collection_ids:
        return False
    if requested.document_ids is not None and document.document_id not in requested.document_ids:
        return False
    # contract 7.1: tags match when at least one matches.
    return requested.tags is None or bool(set(requested.tags) & set(document.tags))


def _approval_satisfied(document: Document) -> bool:  # judgment 3
    return document.security.approval_state in (ApprovalState.NOT_REQUIRED, ApprovalState.APPROVED)


def _owner_or_other_access(context: RequestContext, document: Document) -> bool:  # judgment 4
    return _is_owner(context, document) or has_permission(context, Permission.OTHER_DOCUMENT_ACCESS)


def _base_judgments(context: RequestContext, facts: DocumentFacts) -> bool:
    """Judgments 1, 2 (front-end scope only), 3 and 4 for one document."""
    return (_not_deleted(facts) and _in_access_scope(context.access_scope, facts.document)
            and _approval_satisfied(facts.document) and _owner_or_other_access(context, facts.document))


def _parent_matches(facts: DocumentFacts, parent: DocumentFacts | None) -> bool:
    # A child whose parent was not supplied (or does not match) fails closed.
    link = facts.document.parent
    return link is None or (parent is not None and parent.document_id == link.document_id)


def can_access(context: RequestContext, requested_scope: AccessFilterRequested | None, document: DocumentFacts,
               parent: DocumentFacts | None = None) -> bool:
    """Search and evidence path judgment `can_access` (contract 4.9 judgments 1-5).

    `requested_scope` applies to the document itself only; the parent is checked against judgments 1,
    the front-end part of 2, 3 and 4 without the requested scope (judgment 5).
    """
    if not _parent_matches(document, parent):
        return False
    if not (_base_judgments(context, document) and _in_requested_scope(requested_scope, document.document)):
        return False
    return document.document.parent is None or _base_judgments(context, parent)


def _in_scope_and_present(context: RequestContext, facts: DocumentFacts) -> bool:
    """Judgments 1 and 2 without the requested scope (used by the management and source paths)."""
    return _not_deleted(facts) and _in_access_scope(context.access_scope, facts.document)


def can_provide_source(context: RequestContext, document: DocumentFacts, parent: DocumentFacts | None = None,
                       contained: Sequence[DocumentFacts] = ()) -> bool:
    """Individual source file view/download (contract 4.9 개별 원본 파일 열람·다운로드).

    Judgments 1 and 2 (no requested scope) plus owner or `other_document_download`. Independent of approval,
    publication and assessment. A child also requires the same rule on its parent; a file that contains child
    originals requires it on every contained original. A registered `Document` means the source is stored.
    """
    def allowed(facts: DocumentFacts) -> bool:
        return _in_scope_and_present(context, facts) and (
            _is_owner(context, facts.document) or has_permission(context, Permission.OTHER_DOCUMENT_DOWNLOAD))

    if not _parent_matches(document, parent):
        return False
    family = [document, *([parent] if document.document.parent is not None else []), *contained]
    return all(allowed(facts) for facts in family)


def can_view_status(context: RequestContext, document: DocumentFacts, parent: DocumentFacts | None = None) -> bool:
    """Progress-status path (contract 4.9 관리 경로): judgments 1·2 without the requested scope, and owner,
    `document_approval` or `can_access`."""
    if not _in_scope_and_present(context, document):
        return False
    return (_is_owner(context, document.document) or has_permission(context, Permission.DOCUMENT_APPROVAL)
            or can_access(context, None, document, parent))


def can_review_approval(context: RequestContext, document: DocumentFacts) -> bool:
    """Approval review path (contract 4.9 관리 경로): judgments 1·2 without the requested scope and
    `document_approval`. No team restriction (structure 1.3)."""
    return _in_scope_and_present(context, document) and has_permission(context, Permission.DOCUMENT_APPROVAL)


def check_direct_access(context: RequestContext, document: DocumentFacts | None, parent: DocumentFacts | None = None,
                        *, kind: Literal["document", "evidence"] = "document") -> Error | None:
    """Direct lookup (contract 4.9 직접 조회): a missing and an inaccessible target give the same error."""
    if document is None or not can_access(context, None, document, parent):
        return not_found_error(kind)
    return None


def _parent_of(facts: DocumentFacts, documents: Mapping[DocumentId, DocumentFacts]) -> DocumentFacts | None:
    link = facts.document.parent
    return documents.get(link.document_id) if link is not None else None


def can_access_all(context: RequestContext, document_ids: Iterable[DocumentId],
                   documents: Mapping[DocumentId, DocumentFacts]) -> bool:
    """Relations, entities and derived results (contract 4.9 관계·개체, 파생 결과): every source document must
    pass `can_access`. An unknown id fails. `documents` must also hold the parents of child documents."""
    ids = list(document_ids)
    return bool(ids) and all(
        doc_id in documents and can_access(context, None, documents[doc_id], _parent_of(documents[doc_id], documents))
        for doc_id in ids)


def narrow_requested_scope(context: RequestContext, requested: AccessFilterRequested,
                           candidates: Iterable[DocumentFacts],
                           parents: Mapping[DocumentId, DocumentFacts] | None = None) -> list[DocumentId]:
    """Question scope (contract 4.9 검색 범위): keep the candidates that pass `can_access`.

    Inaccessible and missing documents are dropped silently (no error, warning or count); the result may be
    empty, which the caller treats as an empty target set.
    """
    parents = parents or {}
    return [facts.document_id for facts in candidates
            if can_access(context, requested, facts, _parent_of(facts, parents))]


# Prefilter (contract 4.9 사전 필터)


def build_access_filter(context: RequestContext, requested: AccessFilterRequested | None,
                        excluded_document_ids: Iterable[DocumentId]) -> AccessFilter:
    return AccessFilter(
        scope=context.access_scope,
        requested=requested or AccessFilterRequested(),
        user_id=context.actor.user_id,
        can_access_other_documents=has_permission(context, Permission.OTHER_DOCUMENT_ACCESS),
        excluded_document_ids=sorted(set(excluded_document_ids)),
    )


def filter_allows(access_filter: AccessFilter, facts: DocumentFacts, parent: DocumentFacts | None,
                  snapshot_values: Document | None = None) -> bool:
    """Apply an `AccessFilter` to one document (contract 4.9 사전 필터) with the same judgments as `can_access`:
    deletion, the front-end scope against the current access attributes, approval and the owner condition are
    current values; the requested scope (`requested`) is judged on the snapshot-time values when given
    (`snapshot_values`, contract 4.4 질문 범위); `excluded_document_ids` are out. A child also needs its parent
    to pass judgments 1, 2 (front-end scope), 3 and 4 (judgment 5)."""

    def base(item: DocumentFacts) -> bool:
        return (_not_deleted(item) and _in_access_scope(access_filter.scope, item.document)
                and _approval_satisfied(item.document)
                and (item.document.owner.user_id == access_filter.user_id or access_filter.can_access_other_documents)
                and item.document_id not in access_filter.excluded_document_ids)

    if not _parent_matches(facts, parent) or not base(facts):
        return False
    if not _in_requested_scope(access_filter.requested, snapshot_values or facts.document):
        return False
    return facts.document.parent is None or base(parent)


def compute_excluded_document_ids(context: RequestContext, unsynced: Iterable[DocumentFacts],
                                  run_excluded: Iterable[DocumentId] = (),
                                  parents: Mapping[DocumentId, DocumentFacts] | None = None) -> list[DocumentId]:
    """`AccessFilter.excluded_document_ids`: documents whose index access attributes are not confirmed and that
    the requester cannot access now (current values), plus documents already excluded during the run.

    Documents still accessible are not excluded, so a security state change alone does not hide an owner's or
    approver's accessible document.
    """
    parents = parents or {}
    blocked = {facts.document_id for facts in unsynced
               if not can_access(context, None, facts, _parent_of(facts, parents))}
    return sorted(blocked | set(run_excluded))


# Status view (contract 4.9 DocumentStatusView)


def build_status_view(context: RequestContext, document: DocumentFacts,
                      parent: DocumentFacts | None = None, reprocess=None, extraction=None,
                      reading=None) -> DocumentStatusView | None:
    """`DocumentStatusView` for the progress-status path, or None when that path does not allow it.

    Security fields are only for the owner and `document_approval`. Internal objects are not returned.
    """
    if not can_view_status(context, document, parent):
        return None
    processing = _require_processing(document)
    failure = processing.failure
    view = {
        "document_id": document.document_id,
        "file_name": document.document.file.file_name,
        "phase": processing.phase,
        "refinement_progress": processing.refinement_progress,
        "searchable": document.active_generation is not None and can_access(context, None, document, parent),
        "paused": processing.pause is not None,
        "failure": DocumentFailureSummary(reason=failure.reason, user_action=failure.user_action) if failure else None,
        "warnings": list(processing.quality_warnings),
        "updated_at": processing.updated_at,
    }
    if reprocess is not None:  # `ReprocessStatus` of the latest reprocess (the caller reads the jobs)
        view["reprocess"] = reprocess
    if extraction is not None:  # `ExtractionProgress` of the running extraction (the caller reads the jobs)
        view["extraction"] = extraction
    if reading is not None:  # `ReadingSummary` of the extraction that made the active generation
        view["reading"] = reading
    if processing.pause is not None:  # a leased job finishes its step before it parks
        view["pause_state"] = "stopping" if "leased" in document.job_statuses else "stopped"
    if _is_owner(context, document.document) or has_permission(context, Permission.DOCUMENT_APPROVAL):
        view["assessment_state"] = document.document.security.assessment_state
        view["approval_state"] = document.document.security.approval_state
    return DocumentStatusView(**view)


def visible_duplicate_candidates(context: RequestContext, candidates: Iterable[DocumentFacts],
                                 parents: Mapping[DocumentId, DocumentFacts] | None = None) -> list[DocumentFacts]:
    """Duplicate-upload candidates (plan F-05 내용 5): reuse the progress-status judgment, not `can_access`,
    and leave out deleting/deleted documents (contract 3.14)."""
    parents = parents or {}
    return [facts for facts in candidates
            if (facts.processing is None or facts.processing.phase not in _DELETION_PHASES)
            and can_view_status(context, facts, _parent_of(facts, parents))]


# Change requests (contract 4.9 변경 요청, 3.12, 3.14; plan F-05 처리 중 판정)

ChangeAction = DocumentControlAction | Literal["reprocess", "set_tags", "set_access_tags", "set_revision", "persist"]

_DELETION_PHASES = frozenset({ProcessingPhase.DELETING, ProcessingPhase.DELETED})
# Plan F-05 구현 결정: unfinished ingestion/refinement phases and unfinished job statuses mean "processing".
PROCESSING_PHASES = frozenset({
    ProcessingPhase.UPLOADED, ProcessingPhase.INSPECTING, ProcessingPhase.ASSESSING_SECURITY,
    ProcessingPhase.EXTRACTING, ProcessingPhase.REFINING, ProcessingPhase.HELD_FOR_REVIEW,
})
UNFINISHED_JOB_STATUSES = frozenset({"queued", "leased", "retry_wait", "paused"})
_FINISHED_JOB_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
# Contract 3.14 판정 순서 (1): pending/rejected documents accept only `cancel` among these.
_APPROVAL_GATED_ACTIONS = frozenset({DocumentControlAction.PAUSE, DocumentControlAction.RESUME,
                                     DocumentControlAction.RETRY, "reprocess"})
# Contract 4.9 처리 중 접근 권한 변경: access tag changes and persist (moves the document into a collection).
ACCESS_CHANGING_ACTIONS = frozenset({"set_access_tags", "persist"})


def _require_processing(facts: DocumentFacts) -> DocumentProcessingState:
    if facts.processing is None:
        raise ValueError(f"processing state is required for document {facts.document_id}")
    if facts.processing.document_id != facts.document_id:
        raise ValueError("processing state belongs to another document")
    return facts.processing


def is_processing(facts: DocumentFacts) -> bool:
    """Plan F-05 처리 중 판정: an unfinished phase or an unfinished ingestion job.

    `failed` with no unfinished job is finished; `basic_published`/`completed` with a queued refinement job is
    processing. Unknown job statuses are rejected so that unmapped states cannot pass silently.
    """
    unknown = set(facts.job_statuses) - UNFINISHED_JOB_STATUSES - _FINISHED_JOB_STATUSES
    if unknown:
        raise ValueError(f"unknown job status: {sorted(unknown)}")
    phase = _require_processing(facts).phase
    return phase in PROCESSING_PHASES or any(status in UNFINISHED_JOB_STATUSES for status in facts.job_statuses)


def check_change_request(context: RequestContext, action: ChangeAction, document: DocumentFacts,
                         parent: DocumentFacts | None = None,
                         inheritors: Sequence[DocumentFacts] = ()) -> Error | None:
    """The only rules this system applies to change requests (contract 4.9 변경 요청), in order:

    1. not visible even through the progress-status path → `DOCUMENT_NOT_FOUND`;
    2. approval `pending`/`rejected` and pause/resume/retry/reprocess → `SECURITY_APPROVAL_REQUIRED`;
    3. an access-changing request while the document or any inheriting child is processing → `CONTROL_NOT_ALLOWED`
       for the whole request (plan F-05: all-or-nothing, no deferred requests).

    Whether the requester may change documents at all is decided by the front end. Phase checks of the control
    table (contract 3.14 판정 순서 (2)) belong to the scheduler. Callers re-check under the document lock.
    """
    if not can_view_status(context, document, parent):
        return not_found_error()
    if action in _APPROVAL_GATED_ACTIONS and document.document.security.approval_state in (
            ApprovalState.PENDING, ApprovalState.REJECTED):
        return _security_approval_required()
    if action in ACCESS_CHANGING_ACTIONS:
        for child in inheritors:
            if child.document.parent is None or child.document.parent.document_id != document.document_id:
                raise ValueError(f"{child.document_id} does not inherit from {document.document_id}")
        if any(is_processing(facts) for facts in (document, *inheritors)):
            return _control_not_allowed()
    return None
