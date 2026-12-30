from typing import Literal

from indexer.contract.errors import ErrorCategory


class IndexerError(Exception):
    """A refused request of the leaf modules (parsing, inspection, XLSX query) and the API's own checks
    (authentication, request context). Ingestion services raise `ingestion.errors.IngestionError` instead."""

    def __init__(self, code: str, message: str, status: int = 422, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable


_REQUEST_STATUSES = frozenset({400, 413, 415, 422})
_TRANSIENT_STATUSES = frozenset({408, 409, 429})


def status_cause(status: int) -> Literal["transient", "request", "settings"]:
    """What a provider's HTTP error status says about the cause of a failed call (contract 1.8, 1.10), for every
    model and parser call: `transient` (the same request may succeed later: these and every 5xx), `request` (the
    request as formed: its input, or a parameter it carries), otherwise `settings` (the connection or the model as
    registered: credential, address, model name)."""
    if status in _TRANSIENT_STATUSES or status >= 500:
        return "transient"
    return "request" if status in _REQUEST_STATUSES else "settings"


# The one category (contract 1.8) of each code the leaf modules raise that no service registry lists: parser
# adapters, native extraction and image actions (plan X-02 table: provider detail codes are `unavailable`, request
# problems `invalid_request`, format gaps `unsupported`, page limits `limit_exceeded`).
LEAF_CODES: dict[str, ErrorCategory] = {
    "MODEL_UNAVAILABLE": ErrorCategory.UNSUPPORTED,  # a parser refusing its registered connection or model (1.10)
    "PARSER_CONNECTION_FAILED": ErrorCategory.UNAVAILABLE,
    "PARSER_HTTP_ERROR": ErrorCategory.UNAVAILABLE,
    "PARSER_SYNC_TIMEOUT": ErrorCategory.TIMEOUT,
    "PARSER_REQUEST_REJECTED": ErrorCategory.INVALID_REQUEST,
    "PARSER_FORMAT_UNSUPPORTED": ErrorCategory.UNSUPPORTED,
    "PARSER_INPUT_UNSUPPORTED": ErrorCategory.UNSUPPORTED,  # a part of the source no parser can take (an image)
    "PARSER_PAGE_LIMIT": ErrorCategory.LIMIT_EXCEEDED,
    "PARSER_IMAGE_LIMIT": ErrorCategory.LIMIT_EXCEEDED,  # more pictures than one extraction sends
    "PICTURE_BYTES_UNAVAILABLE": ErrorCategory.UNAVAILABLE,  # the source could not be read for a picture just now
    "PARSE_REQUEST_TERMINATED": ErrorCategory.UNAVAILABLE,
    "PARSE_RESPONSE_INVALID": ErrorCategory.UNAVAILABLE,
    "PARSE_RESULTS_UNAVAILABLE": ErrorCategory.UNAVAILABLE,
    "REMOTE_SUBMISSION_UNKNOWN": ErrorCategory.UNAVAILABLE,
    "PROVIDER_TIMEOUT": ErrorCategory.TIMEOUT,
    "PAGE_LIMIT": ErrorCategory.LIMIT_EXCEEDED,
    "DPI_UNSUPPORTED": ErrorCategory.UNSUPPORTED,
    "INVALID_SETTINGS": ErrorCategory.INVALID_REQUEST,
    # native extraction and image actions of `indexer.parsing` (plan X-02 table)
    "NATIVE_EXTRACTION_EMPTY": ErrorCategory.INVALID_REQUEST,
    "NATIVE_EXTRACTION_FAILED": ErrorCategory.INVALID_REQUEST,
    "NATIVE_FORMAT_UNSUPPORTED": ErrorCategory.UNSUPPORTED,
    "NATIVE_IMAGE_LIMIT": ErrorCategory.LIMIT_EXCEEDED,
    "NATIVE_TABLE_LIMIT": ErrorCategory.LIMIT_EXCEEDED,
    "IMAGE_ACTION_INVALID": ErrorCategory.INVALID_REQUEST,
    "IMAGE_ANALYSIS_NOT_FOUND": ErrorCategory.CONFLICT,
    "IMAGE_ASSET_INVALID": ErrorCategory.INVALID_REQUEST,
    "IMAGE_DESCRIPTION_REQUIRED": ErrorCategory.INVALID_REQUEST,
    "VISUAL_CHECKPOINT_CHANGED": ErrorCategory.CONFLICT,
    "VISUAL_FORMAT_UNSUPPORTED": ErrorCategory.UNSUPPORTED,
    "VISUAL_PARSER_UNSUPPORTED": ErrorCategory.UNSUPPORTED,
    "VISUAL_RESULT_INCOMPLETE": ErrorCategory.UNAVAILABLE,
    "XLSX_QUERY_UNAVAILABLE": ErrorCategory.CONFLICT,
}
