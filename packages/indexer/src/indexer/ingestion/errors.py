"""Ingestion error codes (contract 3.15, 1.8) and the exception the ingestion services raise."""
from indexer.contract.errors import COMMON_CODES, Error, ErrorCategory, make_error
from indexer.contracts import LEAF_CODES

INGESTION_CODES: dict[str, ErrorCategory] = {
    "ENCRYPTED_FILE": ErrorCategory.UNSUPPORTED,
    "INVALID_FORMAT": ErrorCategory.INVALID_REQUEST,
    "UPLOAD_LIMIT": ErrorCategory.LIMIT_EXCEEDED,
    "ARCHIVE_LIMIT": ErrorCategory.LIMIT_EXCEEDED,
    "DISTRIBUTION_RESTRICTED": ErrorCategory.UNSUPPORTED,
    "CONVERSION_TIMEOUT": ErrorCategory.TIMEOUT,
    "CONVERTER_UNAVAILABLE": ErrorCategory.UNAVAILABLE,
    "STALE_WORKER": ErrorCategory.CONFLICT,
    "SECURITY_APPROVAL_REQUIRED": ErrorCategory.CONFLICT,
    "CONTROL_NOT_ALLOWED": ErrorCategory.CONFLICT,
    # Existing API codes kept by the ingestion path (contract 10.4; registry of 3.15 last paragraph).
    "DUPLICATE_DOCUMENT": ErrorCategory.CONFLICT,
    "INVALID_DOCUMENT": ErrorCategory.INVALID_REQUEST,
    "PARSER_FAILED": ErrorCategory.UNAVAILABLE,
    "SECURITY_CONTENT_UNAVAILABLE": ErrorCategory.UNSUPPORTED,
}


def refused_error(code: str, message: str, *, retryable: bool) -> Error:
    """A leaf reader's or parser adapter's refusal (`IndexerError`) as the contract error: its own code and message,
    so the operator and the user see why it failed. The category is the code's own (1.8), wherever it is raised."""
    category = INGESTION_CODES.get(code) or COMMON_CODES.get(code) or LEAF_CODES.get(code, ErrorCategory.INTERNAL)
    return make_error(code, message, category=category).model_copy(update={"retryable": retryable})


def ingestion_error(code: str, message: str, **details) -> Error:
    category = INGESTION_CODES.get(code) or COMMON_CODES[code]
    return make_error(code, message, category=category, **({"details": details} if details else {}))


class IngestionError(Exception):
    """A request to the ingestion services was refused. `error` is the contract `Error` (1.8)."""

    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error

    @property
    def code(self) -> str:
        return self.error.code
