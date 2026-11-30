"""Contract 1.8 errors and 10.5 HTTP status by category."""
from enum import StrEnum

from indexer.contract.base import ContractModel


class ErrorCategory(StrEnum):
    INVALID_REQUEST = "invalid_request"
    NOT_FOUND = "not_found"
    UNSUPPORTED = "unsupported"
    CONFLICT = "conflict"
    POLICY_DENIED = "policy_denied"
    LIMIT_EXCEEDED = "limit_exceeded"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    INTERNAL = "internal"


DEFAULT_RETRYABLE = {category: category in {ErrorCategory.UNAVAILABLE, ErrorCategory.TIMEOUT} for category in ErrorCategory}

HTTP_STATUS = {
    ErrorCategory.INVALID_REQUEST: 422, ErrorCategory.NOT_FOUND: 404, ErrorCategory.UNSUPPORTED: 422,
    ErrorCategory.CONFLICT: 409, ErrorCategory.POLICY_DENIED: 403, ErrorCategory.LIMIT_EXCEEDED: 422,
    ErrorCategory.UNAVAILABLE: 503, ErrorCategory.TIMEOUT: 504, ErrorCategory.INTERNAL: 500,
}
SIZE_LIMIT_STATUS = 413
STATUS_EXCEPTIONS = {"DUPLICATE_DOCUMENT": 409, "INGESTION_FAILED": 502}

COMMON_CODES: dict[str, ErrorCategory] = {
    "INVALID_REQUEST": ErrorCategory.INVALID_REQUEST,
    "UNSUPPORTED_CONTRACT_VERSION": ErrorCategory.INVALID_REQUEST,
    "DOCUMENT_NOT_FOUND": ErrorCategory.NOT_FOUND,
    "RESOURCE_NOT_FOUND": ErrorCategory.NOT_FOUND,
    "EVIDENCE_NOT_FOUND": ErrorCategory.NOT_FOUND,
    "SNAPSHOT_EXPIRED": ErrorCategory.CONFLICT,
    "GENERATION_MISMATCH": ErrorCategory.CONFLICT,
    "CAPABILITY_UNAVAILABLE": ErrorCategory.UNSUPPORTED,
    "EXTERNAL_PROCESSING_DISABLED": ErrorCategory.POLICY_DENIED,
    "PERMISSION_DENIED": ErrorCategory.POLICY_DENIED,
    "SIZE_LIMIT_EXCEEDED": ErrorCategory.LIMIT_EXCEEDED,
    "EXECUTION_LIMIT_EXHAUSTED": ErrorCategory.LIMIT_EXCEEDED,
    "DEPENDENCY_UNAVAILABLE": ErrorCategory.UNAVAILABLE,
    "DEADLINE_EXCEEDED": ErrorCategory.TIMEOUT,
    "INTERNAL_ERROR": ErrorCategory.INTERNAL,
}


class Error(ContractModel):
    code: str
    category: ErrorCategory
    message: str
    retryable: bool
    retry_after_ms: int | None = None
    details: dict[str, str | int | bool] | None = None


def http_status(error: Error, *, size_limit: bool = False) -> int:
    if error.code in STATUS_EXCEPTIONS:
        return STATUS_EXCEPTIONS[error.code]
    if error.category == ErrorCategory.LIMIT_EXCEEDED and size_limit:
        return SIZE_LIMIT_STATUS
    return HTTP_STATUS[error.category]


def make_error(code: str, message: str, *, category: ErrorCategory | None = None, **extra) -> Error:
    category = category or COMMON_CODES[code]
    return Error(code=code, category=category, message=message, retryable=DEFAULT_RETRYABLE[category], **extra)
