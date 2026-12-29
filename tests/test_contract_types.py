"""Plan F-01: contract types for 1.2–1.6, 1.9, 2.4, 3.1, 3.13, 3.14, 4.4 and 4.9 (JSON round trip, null/omit)."""
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from indexer.contract.access import AccessFilter, DocumentStatusView
from indexer.contract.documents import Document
from indexer.contract.ingestion import (
    DocumentControlAction,
    DocumentProcessingState,
    SecurityAssessment,
    SecurityAssessmentSettings,
    SecurityDecision,
    SecurityFinding,
)
from indexer.contract.model_refs import TaskType
from indexer.contract.publication import ReadSnapshot
from indexer.contract.values import (
    Completeness,
    Continuation,
    ElementRange,
    ElementRef,
    EvidenceRef,
    Page,
    SourceLocation,
    SourceRange,
    TypedValue,
)
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_REF = "docs/rag-implementation-plan:reports/02-실무-문서RAG-계약-정의.md"
# Decided ahead of the contract text: every document has its uploader as owner (the text still says `Y?`), and
# the status view carries the processing state's quality warnings (contract 0.5.0, not yet in the text) and the
# state of the latest reprocess apart from the searchable active generation (3.12). The security assessment modes
# (#51), `source_reading` (#56, 2.4 and 3.12), `scope` (#57, 3.12) and `page_ocr` (#59, 2.4 and 3.12) are in the contract text of the working tree (reports/02), not yet
# in that branch. So is `Element.purpose` (#78, 2.3).
ACCEPTED_DIFFERENCES = ["Document: extra page_ocr, source_reading", "ReprocessRequest: extra page_ocr, scope, source_reading",
                        "RepresentationMembership: extra language",
                        "Document: required owner(Y?≠Y)", "DocumentStatusView: extra extraction, pause_state, reading, reprocess, warnings",
                        "EvidenceLedger: extra excluded_document_ids", "SearchResponse: extra check_error, rerank_error, unchecked_ranges",
                        "SecurityAssessment: extra mode", "SecurityAssessmentSettings: extra mode",
                        "TableExtension: extra check_items", "Element: extra purpose"]
TS = "2026-11-30T01:02:03Z"
USER = {"actor_type": "user", "user_id": "u1", "role": "user"}
PROVENANCE = {"origin": "parser", "route": "layout_analysis", "confidence": 0.9}
LOCATION = {"document_id": "d1", "source_unit_id": "p1", "unit_kind": "page", "page_number": 1,
            "bbox": {"x0": 0.1, "y0": 0.2, "x1": 0.5, "y1": 0.6, "rotation": 90}}
ELEMENT_REF = {"document_id": "d1", "generation": 3, "element_id": "e1", "element_type": "table",
               "range": {"kind": "cell_range", "cell_range": {"start_row": 0, "start_col": 0, "end_row": 2,
                                                              "end_col": 1}}}
TYPED_VALUE = {"raw": "12.5%", "value": "0.125", "value_type": "percent", "unit": "%", "unit_state": "confirmed",
               "unit_source": {"scope": "column_header", "element_ref": ELEMENT_REF, "provenance": PROVENANCE},
               "display_format": "0.0%"}
COMPLETENESS = {"state": "partial", "reasons": ["not_classified"],
                "unconfirmed_ranges": [{"document_id": "d1", "source_unit_ids": ["p2"]}, ELEMENT_REF]}
SECURITY_STATE = {"classification": None, "assessment_coverage": COMPLETENESS, "assessment_state": "pending",
                  "latest_assessment_id": None, "approval_state": "not_evaluated",
                  "approval_basis_assessment_ids": [], "state_version": 1, "updated_at": TS}
ERROR = {"code": "DEPENDENCY_UNAVAILABLE", "category": "unavailable", "message": "down", "retryable": True}
CONTEXT = {"actor": USER, "access_scope": {"access_tags": ["t"], "scope_version": "v1"},
           "data_policy": {"external_transfer": "allowed", "policy_version": "p1"}}


def roundtrip(model, data):
    """Parse contract-shaped JSON, serialize, and parse the serialized JSON again."""
    first = model.model_validate(data).to_contract()
    second = model.model_validate(json.loads(json.dumps(first))).to_contract()
    assert first == second
    return first


def evidence(**changes):
    return {"kind": "element", "document_ids": ["d1"], "element_ref": ELEMENT_REF, "snapshot_id": "s1",
            "source_locations": [LOCATION], "values": [TYPED_VALUE], "provenance": PROVENANCE,
            "quality_status": "accepted", "content_hash": "sha256:ab"} | changes


def assessment(**changes):
    return {"assessment_id": "a1", "document_id": "d1", "trigger": "upload",
            "target": {"generation": None, "items": [{"source_range": {"document_id": "d1"},
                                                      "evidence_kind": "body_text", "content_hash": "sha256:cd"}]},
            "execution_status": "succeeded", "classification": "sensitive",
            "provenance": {"origin": "model_generated", "confidence": None},
            "findings": [{"category": "personal_info", "reason": "주민번호", "source_locations": [LOCATION],
                          "confidence": 0.8, "provenance": {"origin": "model_generated", "confidence": 0.8}}],
            "criteria": {"base_version": "b1", "additional_instructions_version": None},
            "model": {"model": {"model_id": "llm.a", "model_version": 2}, "provider_id": "p", "connection_version": 1,
                      "provider_model_name": "m", "settings_hash": "sha256:ef", "selected_by": "task_default"},
            "requested_by": USER, "assessed_at": TS} | changes


# values.py — 1.2, 1.3, 1.4, 1.5, 1.6, 1.9


def test_values_roundtrip_and_omitted_fields():
    out = roundtrip(EvidenceRef, evidence(inputs=[evidence()]))
    assert out["inputs"][0]["element_ref"]["range"]["cell_range"]["end_col"] == 1
    assert "run_id" not in out and "excerpt" not in out and "attempt_id" not in out["provenance"]
    assert out["values"][0]["value"] == "0.125"
    completeness = Completeness.model_validate(COMPLETENESS)
    assert isinstance(completeness.unconfirmed_ranges[0], SourceRange)
    assert isinstance(completeness.unconfirmed_ranges[1], ElementRef)
    assert roundtrip(Completeness, COMPLETENESS) == COMPLETENESS
    assert roundtrip(SourceLocation, LOCATION) == LOCATION


def test_values_null_vs_omitted_and_decimal_serialization():
    value = TypedValue(raw=None, value=Decimal(1500), value_type="currency", scale=Decimal(1000))
    assert value.to_contract() == {"raw": None, "value": "1500", "value_type": "currency", "scale": "1000"}
    with pytest.raises(ValidationError):
        TypedValue.model_validate({"value": None, "value_type": "empty"})  # raw is Y?: must be present
    with pytest.raises(ValidationError):
        TypedValue.model_validate({"raw": "x", "value": "x", "value_type": "text", "scale": "0"})
    page = Page[ElementRef].model_validate({"items": [ELEMENT_REF], "total_count": None,
                                            "continuation": {"has_more": True, "next_cursor": "c2"}})
    assert roundtrip(Page[ElementRef], page.to_contract())["total_count"] is None


def test_values_explicit_validators():
    with pytest.raises(ValidationError):  # kind must match the single filled field
        ElementRange.model_validate({"kind": "nodes", "field_ids": ["f1"]})
    with pytest.raises(ValidationError):
        ElementRange.model_validate({"kind": "char_span", "char_span": {"start": 0, "end": 3},
                                     "node_ids": ["n1"]})
    assert ElementRange.model_validate({"kind": "row_range", "row_range": {"start_row": 1, "end_row": 4}})
    with pytest.raises(ValidationError):
        EvidenceRef.model_validate(evidence(element_ref=None))
    with pytest.raises(ValidationError):
        EvidenceRef.model_validate(evidence(document_ids=["d1", "d2"]))
    with pytest.raises(ValidationError):
        EvidenceRef.model_validate(evidence(kind="query_result", element_ref=None, run_id="r1", tool_call_id="t1"))
    check = {"check_id": "c1", "method": "exact_match_scan", "conditions": ["x = 1"],
             "checked_ranges": [ELEMENT_REF], "exhaustive": True, "tool_call_ids": []}
    out = roundtrip(EvidenceRef, evidence(kind="check_result", element_ref=None, run_id="r1", check_result=check,
                                          document_ids=[], source_locations=[]))
    assert out["check_result"]["checked_ranges"][0]["generation"] == 3
    with pytest.raises(ValidationError):
        Completeness.model_validate({"state": "complete", "reasons": ["unknown"]})
    with pytest.raises(ValidationError):
        SourceRange.model_validate({"document_id": "d2", "source_locations": [LOCATION]})
    with pytest.raises(ValidationError):
        Continuation(has_more=False, next_cursor="c")


def test_values_reject_unknown_enum():
    with pytest.raises(ValidationError):
        EvidenceRef.model_validate(evidence(quality_status="good"))
    with pytest.raises(ValidationError):
        TypedValue.model_validate(TYPED_VALUE | {"value_type": "money"})


# ingestion.py — 3.1, 3.13, 3.14


def test_ingestion_roundtrip_and_omitted_fields():
    state = {"document_id": "d1", "phase": "failed", "refinement_progress": None,
             "region_status_counts": {"accepted": 3, "failed": 1}, "quality_warnings": [],
             "failure": {"reason": "encrypted", "error": ERROR, "user_action": "reupload_decrypted"},
             "pause": None, "updated_at": TS}
    out = roundtrip(DocumentProcessingState, state)
    assert out["pause"] is None and "retry_scheduled_at" not in out["failure"]
    out = roundtrip(SecurityAssessment, assessment())
    assert out["target"]["generation"] is None and "error" not in out and "run_id" not in out
    decision = {"decision_id": "sd1", "document_id": "d1", "assessment_ids": ["a1"], "expected_state_version": 2,
                "decision": "approved", "reason": "업무상 필요", "decided_by": USER | {"role": "manager"},
                "decided_at": TS}
    assert roundtrip(SecurityDecision, decision)["decision"] == "approved"
    settings = {"base_instructions_version": "b1", "additional_instructions": None,
                "additional_instructions_version": None, "updated_by": USER, "updated_at": TS}
    assert roundtrip(SecurityAssessmentSettings, settings)["additional_instructions"] is None
    assert [action.value for action in DocumentControlAction] == ["cancel", "pause", "resume", "retry"]


def test_ingestion_explicit_validators():
    with pytest.raises(ValidationError):  # failure is required when phase = failed
        DocumentProcessingState.model_validate({"document_id": "d1", "phase": "failed", "refinement_progress": None,
                                                "region_status_counts": {}, "quality_warnings": [], "pause": None,
                                                "updated_at": TS})
    with pytest.raises(ValidationError):  # failed assessment: error required
        SecurityAssessment.model_validate(assessment(execution_status="failed", classification=None))
    with pytest.raises(ValidationError):  # failed assessment: classification null
        SecurityAssessment.model_validate(assessment(execution_status="failed", error=ERROR))
    failed = roundtrip(SecurityAssessment, assessment(execution_status="failed", classification=None, error=ERROR,
                                                      findings=[], model=None))
    assert failed["classification"] is None and failed["model"] is None
    with pytest.raises(ValidationError):  # upload assessment has no generation
        SecurityAssessment.model_validate(assessment(target={"generation": 2, "items": []}))
    with pytest.raises(ValidationError):  # finding origin is model_generated
        SecurityFinding.model_validate({"category": "c", "reason": "r", "source_locations": [], "confidence": None,
                                        "provenance": {"origin": "parser", "confidence": None}})


def test_ingestion_reject_unknown_enum():
    with pytest.raises(ValidationError):
        SecurityAssessment.model_validate(assessment(classification="secret"))
    with pytest.raises(ValueError):
        DocumentControlAction("delete")


# documents.py — 2.4


def document(**changes):
    return {"document_id": "d1", "collection_id": "c1", "tags": ["예산"], "title": None,
            "file": {"file_name": "a.pdf", "media_type": "application/pdf", "size_bytes": 10, "sha256": "ab",
                     "object_key": "objects/ab"},
            "format": "pdf", "category_segments": None, "validity": "effective", "effective_date": "2026-01-01",
            "language": "ko", "access_tags": ["t"],
            "data_policy": {"external_transfer": "denied", "policy_version": "p1"}, "owner": USER,
            "security": SECURITY_STATE, "model_selection": {"embedding": ["emb.a", "emb.b"], "ocr": ["ocr.a"]},
            "created_at": TS, "retention": {"retention_expires_at": None, "legal_hold": False}} | changes


def test_document_roundtrip_and_omitted_fields():
    out = roundtrip(Document, document())
    assert out["title"] is None and out["category_segments"] is None and out["effective_date"] == "2026-01-01"
    assert "parent" not in out and "conversation_id" not in out
    assert Document.model_validate(document()).model_selection[TaskType.EMBEDDING] == ["emb.a", "emb.b"]
    child = roundtrip(Document, document(parent={"document_id": "d0", "attachment_path": ["a.zip"]}))
    assert child["owner"] == USER and child["parent"]["attachment_path"] == ["a.zip"]
    for owner in (None, {"actor_type": "system", "system_component": "indexer"}):  # owner is the uploading user
        with pytest.raises(ValidationError):
            Document.model_validate(document(owner=owner))
    with pytest.raises(ValidationError):
        Document.model_validate({k: v for k, v in document().items() if k != "owner"})


def test_document_reject_unknown_enum():
    with pytest.raises(ValidationError):
        Document.model_validate(document(format="rtf"))
    with pytest.raises(ValidationError):
        Document.model_validate(document(validity="expired"))
    with pytest.raises(ValidationError):
        Document.model_validate(document(model_selection={"summarize": ["m"]}))


# publication.py — 4.4, access.py — 4.9


def test_publication_and_access_roundtrip():
    snapshot = {"snapshot_id": "s1", "captured_at": TS, "request_context": CONTEXT, "expires_at": None,
                "embedding_spaces": [{"embedding_model_id": "emb.a", "embedding_contract": "sha256:aa",
                                      "query_model": {"model_id": "emb.a", "model_version": 1},
                                      "query_connection_version": 2}]}
    assert roundtrip(ReadSnapshot, snapshot)["expires_at"] is None
    access_filter = {"scope": CONTEXT["access_scope"], "requested": {"tags": ["예산"]}, "user_id": "u1",
                     "can_access_other_documents": False, "excluded_document_ids": ["d9"]}
    assert roundtrip(AccessFilter, access_filter)["requested"] == {"tags": ["예산"]}
    view = {"document_id": "d1", "file_name": "a.pdf", "phase": "assessing_security", "refinement_progress": None,
            "searchable": False, "paused": False, "failure": None, "warnings": [], "updated_at": TS}
    out = roundtrip(DocumentStatusView, view)
    assert "assessment_state" not in out and "approval_state" not in out and out["failure"] is None
    owner_view = roundtrip(DocumentStatusView, view | {"assessment_state": "succeeded", "approval_state": "pending"})
    assert owner_view["approval_state"] == "pending"
    assert out["warnings"] == []
    with pytest.raises(ValidationError):  # required (0.5.0): an empty list when there is none
        DocumentStatusView.model_validate({key: value for key, value in view.items() if key != "warnings"})
    with pytest.raises(ValidationError):
        DocumentStatusView.model_validate(view | {"phase": "queued"})
    with pytest.raises(ValidationError):
        DocumentStatusView.model_validate(view | {"failure": {"reason": "encrypted", "user_action": "panic"}})


# scripts/check_contract_types.py


def run_check(path):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "check_contract_types.py"), str(path)],
                          check=False, capture_output=True, text=True, cwd=ROOT)


def test_check_script_reports_differences(tmp_path):
    contract = tmp_path / "contract.md"
    contract.write_text("**`CharSpan`**: `{ start: integer, stop?: integer }`.\n\n"
                        "**`SourceFile`**\n\n| 필드 | 타입 | 필수 | 설명 |\n|---|---|---|---|\n"
                        "| `file_name` | `string` | Y | |\n| `size_bytes` | `integer \\| null` | Y? | |\n",
                        encoding="utf-8")
    result = run_check(contract)
    assert result.returncode == 1
    assert "CharSpan: missing stop" in result.stdout and "CharSpan: extra end" in result.stdout
    assert "SourceFile: extra media_type, object_key, sha256" in result.stdout
    assert "SourceFile: required size_bytes(Y?≠Y)" in result.stdout


def test_check_script_matches_contract(tmp_path):
    shown = subprocess.run(["git", "show", CONTRACT_REF], check=False, capture_output=True, cwd=ROOT)
    if shown.returncode != 0:
        pytest.skip("contract document is not available from git")
    contract = tmp_path / "contract.md"
    contract.write_bytes(shown.stdout)
    result = run_check(contract)
    reported = [line for line in result.stdout.splitlines()
                if ": " in line and not line.startswith(("checked ", "code types ", "differences: "))]
    assert sorted(reported) == sorted(ACCEPTED_DIFFERENCES), result.stdout + result.stderr
    assert f"differences: {len(ACCEPTED_DIFFERENCES)}" in result.stdout
