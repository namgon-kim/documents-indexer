"""Contract 11.1 `access`: request permissions and document access judgments (contract 1.7, 4.9; plan F-05)."""
from indexer.access.judgment import (
    ACCESS_CHANGING_ACTIONS,
    PROCESSING_PHASES,
    UNFINISHED_JOB_STATUSES,
    ChangeAction,
    DocumentFacts,
    build_access_filter,
    build_status_view,
    can_access,
    can_access_all,
    can_provide_source,
    can_review_approval,
    can_view_status,
    check_change_request,
    check_direct_access,
    compute_excluded_document_ids,
    filter_allows,
    has_permission,
    is_processing,
    narrow_requested_scope,
    not_found_error,
    permission_denied_error,
    visible_duplicate_candidates,
)
from indexer.contract.common import access_fingerprint, permissions_for

__all__ = [
    "ACCESS_CHANGING_ACTIONS", "PROCESSING_PHASES", "UNFINISHED_JOB_STATUSES", "ChangeAction", "DocumentFacts",
    "access_fingerprint", "build_access_filter", "build_status_view", "can_access", "can_access_all",
    "can_provide_source", "can_review_approval", "can_view_status", "check_change_request", "check_direct_access",
    "compute_excluded_document_ids", "filter_allows", "has_permission", "is_processing", "narrow_requested_scope", "not_found_error",
    "permission_denied_error", "permissions_for", "visible_duplicate_candidates",
]
