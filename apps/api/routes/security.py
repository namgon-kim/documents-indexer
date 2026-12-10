"""Security approval review and assessment settings (contract 3.13, 4.9 승인 검토, 10.2; plan X-05).

Review endpoints need `document_approval` (`PERMISSION_DENIED` otherwise) and judgments 1·2 of 4.9 per
document (`can_review_approval`); their results are management-path data and never search evidence. The
settings endpoints use the settings access check of 10.1.
"""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from indexer.access import DocumentFacts, can_review_approval
from indexer.contract.common import Permission, access_fingerprint
from indexer.contract.documents import Document
from indexer.contract.errors import make_error
from indexer.contract.ingestion import ApprovalState, SecurityAssessmentMode
from indexer.security import SecurityServiceError
from pydantic import Field

from apps.api.deps import (
    BASE_NOT_LOADED,
    Body,
    ServicesDep,
    document_id,
    require_permission,
    settings_access,
    signed_in,
)
from apps.api.request_context import RequestContextDep

router = APIRouter()
PAGE_SIZE = 50
LIST_REVIEWS = "api.security_reviews"


class DecisionBody(Body):
    assessment_ids: list[str] = Field(min_length=1, max_length=1000)
    expected_state_version: int = Field(ge=1)
    decision: Literal["approved", "rejected"]
    reason: str = Field(min_length=1, max_length=2000)


class SettingsBody(Body):
    additional_instructions: Annotated[str, Field(max_length=20000)] | None
    expected_updated_at: datetime | None = None
    # the assessment mode (3.13 #51); omitted: the mode in force is kept. `content` is refused until implemented
    mode: SecurityAssessmentMode | None = None


@router.get("/v1/security-reviews", dependencies=[Depends(signed_in)])
def security_reviews(context: RequestContextDep, s: ServicesDep, approval_state: ApprovalState = ApprovalState.PENDING,
                     cursor: str | None = None):
    """`Page<{document_id, title, file_name, owner, security, latest_assessment}>`. `file_name` is added to the
    contract item so the list can name documents without a title."""
    require_permission(context, Permission.DOCUMENT_APPROVAL)
    stores = s.ingestion.runtime.stores

    def reviewable(document: Document) -> bool:
        return (document.security.approval_state == approval_state
                and can_review_approval(context, DocumentFacts(document=document)))

    conditions = {"fingerprint": access_fingerprint(context), "approval_state": approval_state.value}
    if approval_state == ApprovalState.PENDING:
        page = stores.security.list_pending(reviewable, cursor, PAGE_SIZE, conditions=conditions)
    else:
        page = stores.documents.list_documents(reviewable, cursor, PAGE_SIZE, conditions=conditions,
                                               operation=LIST_REVIEWS)
    items = []
    for document in page.items:
        latest_id = document.security.latest_assessment_id
        latest = stores.security.get_assessment(latest_id) if latest_id else None
        items.append({"document_id": document.document_id, "title": document.title,
                      "file_name": document.file.file_name, "owner": document.owner.to_contract(),
                      "security": document.security.to_contract(),
                      "latest_assessment": latest.to_contract() if latest else None})
    return {"items": items, "continuation": page.continuation.to_contract(), "total_count": None}


@router.get("/v1/documents/{doc}/security", dependencies=[Depends(signed_in)])
def document_security(context: RequestContextDep, s: ServicesDep, doc: UUID):
    security = s.ingestion.security
    state, assessments, decisions = security.review_snapshot(context, document_id(doc))  # one consistent view
    return {"state": state.to_contract(), "assessments": [item.to_contract() for item in assessments],
            "decisions": [item.to_contract() for item in decisions]}


@router.post("/v1/documents/{doc}/security/decisions", dependencies=[Depends(signed_in)])
def decide(context: RequestContextDep, s: ServicesDep, doc: UUID, body: DecisionBody):
    """3.13 decision; `SECURITY_DECISION_STALE` when the state moved since the reviewer read it. Returns the
    document's `DocumentStatusView` (the approver passes the progress-status path)."""
    target = document_id(doc)
    s.ingestion.security.decide(context, target, body.assessment_ids, body.expected_state_version, body.decision,
                                body.reason)
    return s.ingestion.control.status(context, target).model_dump(mode="json")


# --- settings ------------------------------------------------------------------------------------------------


def _settings_view(s) -> dict:
    saved = s.ingestion.security.settings()
    if saved is not None:
        return saved.model_copy(update={"base_instructions_version": s.ingestion.security.criteria()[0].base_version}).to_contract()
    # Nothing saved yet: the base version only (no updater, no time — there was no save).
    return {"base_instructions_version": s.ingestion.security.criteria()[0].base_version,
            "additional_instructions": None, "additional_instructions_version": None, "updated_by": None,
            "updated_at": None, "mode": s.ingestion.security.mode().value}


@router.get("/v1/security-assessment-settings", dependencies=[Depends(settings_access)])
def get_settings(s: ServicesDep):
    return _settings_view(s)


@router.put("/v1/security-assessment-settings", dependencies=[Depends(settings_access)])
def put_settings(context: RequestContextDep, s: ServicesDep, body: SettingsBody):
    """A new revision with a new `additional_instructions_version`; existing documents are not re-assessed."""
    if s.ingestion.security.criteria()[0].base_version == BASE_NOT_LOADED:
        raise SecurityServiceError(make_error(
            "DEPENDENCY_UNAVAILABLE", "기본 판별 지침이 설정되지 않아 판별 설정을 저장할 수 없습니다."))
    text = body.additional_instructions.strip() if body.additional_instructions else None
    # 3.13 방식 전환 (#51): the save and the registration of the documents only the disabled mode handled are one
    # transaction, so a save never stands without them (documents still processing register when they end)
    with s.ingestion.runtime.stores.db.transaction():
        saved = s.ingestion.security.save_settings(
            text or None, context.actor, check_revision="expected_updated_at" in body.model_fields_set,
            expected_updated_at=body.expected_updated_at, mode=body.mode)
        if saved.mode == SecurityAssessmentMode.DOCUMENT:
            s.ingestion.control.reassess_skipped()
    return saved.to_contract()
