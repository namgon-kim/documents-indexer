"""Contract 11.1 `security`: security assessment, classification combination and approval (contract 3.13).

The only module that checks whether content was assessed, records assessments and decisions and saves the
assessment settings (contract 11.2, plan F-10; enforced by `tests/test_module_dependencies.py`).
"""
from indexer.security.items import (
    AssessmentItem,
    assessment_value,
    content_hash,
    coverage_of,
    make_item,
)
from indexer.security.rules import approval_needed, derive_next_state, is_searchable
from indexer.security.service import (
    NOT_COMPLETED,
    SECURITY_CHECK_INCOMPLETE,
    AssessmentDeferred,
    AssessmentOutcome,
    AssessmentOutput,
    AssessmentRequest,
    Assessor,
    AssessorReply,
    BaseInstructions,
    ProvisionCheck,
    SecurityService,
    SecurityServiceError,
    check_incomplete_error,
)

__all__ = [
    "NOT_COMPLETED",
    "SECURITY_CHECK_INCOMPLETE",
    "AssessmentDeferred",
    "AssessmentItem",
    "AssessmentOutcome",
    "AssessmentOutput",
    "AssessmentRequest",
    "Assessor",
    "AssessorReply",
    "BaseInstructions",
    "ProvisionCheck",
    "SecurityService",
    "SecurityServiceError",
    "approval_needed",
    "assessment_value",
    "check_incomplete_error",
    "content_hash",
    "coverage_of",
    "derive_next_state",
    "is_searchable",
    "make_item",
]
