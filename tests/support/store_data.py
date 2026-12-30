"""Contract-valid sample records for the store tests."""
from datetime import UTC, datetime

from indexer.contract.common import Actor
from indexer.contract.ingestion import (
    DocumentSecurityState,
    SecurityAssessment,
    SecurityDecision,
)
from indexer.contract.runs import Run
from indexer.contract.values import Completeness
from indexer.store.documents.interface import DocumentMeta

TS = datetime(2026, 1, 1, tzinfo=UTC)
USER = Actor(actor_type="user", user_id="u1", role="user")
ADMIN = Actor(actor_type="user", user_id="admin", role="admin")
LIMITS = {"max_logical_depth": 3, "max_actions": 20, "max_tool_calls": 20, "max_model_calls": 20,
          "max_model_tokens": 100000, "max_wall_time_ms": 60000, "max_parallel_actions": 2,
          "max_retries_per_action": 1}
ZERO = {key: 0 for key in LIMITS}
CONTEXT = {"actor": USER.to_contract(),
           "access_scope": {"collection_ids": ["c1"], "scope_version": "s1"},
           "data_policy": {"external_transfer": "allowed", "policy_version": "p1"}}


def meta(document_id="d1", *, owner=USER, parent=None, tags=("a",), access_tags=("team",), collection="c1",
         source_reading=None) -> DocumentMeta:
    values = {
        "document_id": document_id, "collection_id": collection, "tags": list(tags), "title": None,
        "file": {"file_name": "a.pdf", "media_type": "application/pdf", "size_bytes": 3, "sha256": "ab" * 32,
                 "object_key": f"documents/{document_id}/source"},
        "format": "pdf", "category_segments": None, "validity": "effective", "effective_date": None,
        "language": None, "access_tags": list(access_tags),
        "data_policy": {"external_transfer": "allowed", "policy_version": "p1"},
        "owner": owner.to_contract(), "created_at": TS,
        "retention": {"retention_expires_at": None, "legal_hold": False},
    }
    if source_reading is not None:
        values["source_reading"] = source_reading.to_contract()
    if parent:
        values["parent"] = {"document_id": parent, "attachment_path": ["a.zip", "b.pdf"]}
    return DocumentMeta.model_validate(values)


def target(document_id="d1", content_hash="sha256:" + "1" * 64, unit="u1"):
    return {"generation": None, "source_sha256": "sha256:" + "f" * 64, "items": [{"source_range": {"document_id": document_id, "source_unit_ids": [unit]},
                                           "evidence_kind": "body_text", "content_hash": content_hash}]}


def assessment(assessment_id="a1", document_id="d1", *, classification="general", status="succeeded",
               trigger="upload", content_hash="sha256:" + "1" * 64, unit="u1") -> SecurityAssessment:
    values = {
        "assessment_id": assessment_id, "document_id": document_id, "trigger": trigger,
        "target": target(document_id, content_hash, unit) | ({"generation": 1} if trigger != "upload" else {}),
        "execution_status": status, "classification": classification if status == "succeeded" else None,
        "provenance": {"origin": "model_generated", "confidence": 0.9}, "findings": [],
        "criteria": {"base_version": "b1", "additional_instructions_version": None}, "model": None,
        "requested_by": USER.to_contract(), "assessed_at": TS, "mode": "document",
    }
    if status == "failed":
        values["error"] = {"code": "LLM_TIMEOUT", "category": "timeout", "message": "timeout", "retryable": True}
    return SecurityAssessment.model_validate(values)


def derived(state: DocumentSecurityState, recorded: SecurityAssessment, approval: str,
            basis: list[str] | None = None) -> DocumentSecurityState:
    """A next state as the security module would derive it (the derivation itself is not under test here)."""
    return state.model_copy(update={
        "classification": recorded.classification or "undetermined",
        "assessment_coverage": Completeness(state="partial", reasons=["not_classified"]),
        "assessment_state": recorded.execution_status, "latest_assessment_id": recorded.assessment_id,
        "approval_state": approval, "approval_basis_assessment_ids": basis or [recorded.assessment_id]})


def decision(decision_id="x1", document_id="d1", *, assessment_ids=("a1",), expected=2, verdict="approved"
             ) -> SecurityDecision:
    return SecurityDecision.model_validate({
        "decision_id": decision_id, "document_id": document_id, "assessment_ids": list(assessment_ids),
        "expected_state_version": expected, "decision": verdict, "reason": "checked",
        "decided_by": ADMIN.to_contract(), "decided_at": TS})


def run(run_id="r1", conversation_id=None) -> Run:
    request = {"run_id": run_id, "question": "q", "requested_scope": {"published_only": True},
               "answer_options": {"allow_partial": True, "output_format": None}, "request_context": CONTEXT,
               "created_at": TS}
    if conversation_id:
        request["conversation_id"] = conversation_id
    return Run.model_validate({
        "run_id": run_id, "request": request, "snapshot_id": "s1", "status": "queued", "stop_reason": None,
        "limits": LIMITS, "usage": {"used": ZERO, "reserved": ZERO}, "model_usages": [], "lease": None,
        "cancel_requested": None, "contract_version": "0.4.0", "started_at": TS, "finished_at": None})


def answer(run_id="r1", stop_reason="goals_resolved", status="answered") -> dict:
    return {"run_id": run_id, "answer_status": status, "body": "ok", "citations": [], "claims": [], "goals": [],
            "coverage": [], "clarifications": [], "stop_reason": stop_reason, "snapshot_id": "s1",
            "completed_at": TS.isoformat()}


def ledger(run_id="r1", version=1) -> dict:
    return {"run_id": run_id, "state_version": version, "snapshot_id": "s1", "goals": [], "requirements": [],
            "checks": [], "evidence": [], "actions": []}
