"""Contract 11.1 `security`: security assessment, classification combination and approval (contract 3.13).

The only module that checks whether content was assessed, records assessments and decisions and saves the
assessment settings (contract 11.2, plan F-10; enforced by `tests/test_module_dependencies.py`).
"""
from indexer.security.items import (
    AssessmentItem,
    assessment_value,
    content_hash,
    legacy_element_item,
    make_item,
)
from indexer.security.rules import ApprovalRuleUndecided, approval_needed, derive_next_state, is_searchable
from indexer.security.service import (
    AssessmentOutcome,
    AssessmentOutput,
    AssessmentRequest,
    Assessor,
    AssessorReply,
    BaseInstructions,
    ProvisionCheck,
    SecurityService,
    SecurityServiceError,
)

__all__ = [
    "ApprovalRuleUndecided", "AssessmentItem", "AssessmentOutcome", "AssessmentOutput", "AssessmentRequest",
    "Assessor", "AssessorReply", "BaseInstructions", "ProvisionCheck", "SecurityService", "SecurityServiceError",
    "approval_needed", "assessment_value", "content_hash", "derive_next_state", "is_searchable",
    "legacy_element_item", "make_item",
]
