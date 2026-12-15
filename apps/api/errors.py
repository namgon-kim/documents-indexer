"""Contract 10.5 error responses and the one code → category registry of the HTTP boundary (plan X-02).

Every error code the services, stores and API checks raise is listed once here with its `ErrorCategory`; the
HTTP status comes from the category (10.5 table) except the kept statuses below. A test checks that every code
written in the code base is in the registry (`tests/test_api_contract_boundary.py`).

Kept statuses (plan X-02 구현 결정): `AUTH_REQUIRED` stays 401 (the settings access check of 10.1 keeps the
login session behaviour and the web returns to the login screen on 401), `DUPLICATE_DOCUMENT` 409 and
`INGESTION_FAILED` 502 (10.5). A size limit (`UPLOAD_LIMIT`) is 413.
"""
from fastapi import Request
from fastapi.responses import JSONResponse
from indexer.contract.errors import COMMON_CODES, Error, ErrorCategory, http_status
from indexer.contracts import IndexerError
from indexer.ingestion.errors import INGESTION_CODES
from indexer.model_registry.errors import MODEL_CODES
from indexer.store.errors import STORE_CODES
from indexer.tools.common import TOOL_CODES

# Codes of the API's own checks (authentication, sessions, embedding) and of the existing parser adapters
# (`indexer.parsing`), which reach callers only inside a failed job's `Error`.
API_CODES: dict[str, ErrorCategory] = {
    "AUTH_REQUIRED": ErrorCategory.POLICY_DENIED,  # 401 kept
    "AUTH_NOT_CONFIGURED": ErrorCategory.UNAVAILABLE,
    "ORIGIN_FORBIDDEN": ErrorCategory.POLICY_DENIED,
    "CSRF_FORBIDDEN": ErrorCategory.POLICY_DENIED,
    "SETTINGS_FORBIDDEN": ErrorCategory.POLICY_DENIED,
    "EMBED_FORBIDDEN": ErrorCategory.POLICY_DENIED,
    "EMBED_CODE_REUSED": ErrorCategory.POLICY_DENIED,
    "LENGTH_REQUIRED": ErrorCategory.INVALID_REQUEST,  # 411 → 422 (plan X-02)
    "INGESTION_FAILED": ErrorCategory.UNAVAILABLE,  # 502 kept
    # 8.7 run codes not raised through the store registry
    "RUN_NOT_FOUND": ErrorCategory.NOT_FOUND,
    "LLM_INVALID_RESPONSE": ErrorCategory.UNAVAILABLE,
    "MODEL_REQUEST_REJECTED": ErrorCategory.UNAVAILABLE,  # the provider refused the model's parameters (settings)
    # parser adapters (plan X-02 table: provider detail codes are `unavailable`, request problems
    # `invalid_request`, format gaps `unsupported`, page limits `limit_exceeded`)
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
    "TYPE_BUNDLE_INVALID": ErrorCategory.INTERNAL,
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

STATUS_OVERRIDES = {"AUTH_REQUIRED": 401}


def _registry() -> dict[str, ErrorCategory]:
    merged: dict[str, ErrorCategory] = {}
    for source in (COMMON_CODES, STORE_CODES, INGESTION_CODES, MODEL_CODES, TOOL_CODES, API_CODES):
        for code, category in source.items():
            if merged.setdefault(code, category) != category:
                raise ValueError(f"error code {code} has two categories")
    return merged


ERROR_REGISTRY: dict[str, ErrorCategory] = _registry()


def category_of(code: str) -> ErrorCategory:
    return ERROR_REGISTRY.get(code, ErrorCategory.INTERNAL)


def status_of(error: Error) -> int:
    if error.code in STATUS_OVERRIDES:
        return STATUS_OVERRIDES[error.code]
    return http_status(error, size_limit=error.code in {"UPLOAD_LIMIT", "SIZE_LIMIT_EXCEEDED", "ARCHIVE_LIMIT"})


def error_body(request: Request, error: Error) -> dict:
    body = {"code": error.code, "message": error.message, "request_id": getattr(request.state, "request_id", None),
            "category": error.category.value, "retryable": error.retryable}
    if error.retry_after_ms is not None:
        body["retry_after_ms"] = error.retry_after_ms
    if error.details:
        body["details"] = error.details
    return {"error": body}


def contract_response(request: Request, error: Error) -> JSONResponse:
    return JSONResponse(status_code=status_of(error), content=error_body(request, error))


def as_contract(error: IndexerError) -> Error:
    """An `IndexerError` of the API's own checks as the contract `Error` with its registered category."""
    contract = getattr(error, "error", None)
    if contract is not None:
        return contract
    category = category_of(error.code)
    return Error(code=error.code, category=category, message=error.message,
                 retryable=bool(error.retryable) or category in {ErrorCategory.UNAVAILABLE, ErrorCategory.TIMEOUT})


def indexer_error_response(request: Request, error: IndexerError) -> JSONResponse:
    return contract_response(request, as_contract(error))
