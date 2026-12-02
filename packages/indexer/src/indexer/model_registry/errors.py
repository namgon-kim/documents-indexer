"""Contract 1.10 model registration error codes."""
from indexer.contract.errors import COMMON_CODES, Error, ErrorCategory, make_error

MODEL_CODES: dict[str, ErrorCategory] = {
    "MODEL_NOT_FOUND": ErrorCategory.NOT_FOUND,
    "PROVIDER_NOT_FOUND": ErrorCategory.NOT_FOUND,
    "MODEL_TYPE_MISMATCH": ErrorCategory.INVALID_REQUEST,
    "MODEL_UNAVAILABLE": ErrorCategory.UNSUPPORTED,
    "MODEL_IN_USE": ErrorCategory.CONFLICT,
    # Explicit operator edits may be rejected with this conflict; raw store signals stay internal.
    "STATE_VERSION_MISMATCH": ErrorCategory.CONFLICT,
    "PROVIDER_VALIDATION_FAILED": ErrorCategory.INVALID_REQUEST,
}


class ModelError(Exception):
    """A registry or gateway rule rejected the operation. `error` is the contract `Error` (1.8)."""

    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error

    @property
    def code(self) -> str:
        return self.error.code


def model_error(code: str, message: str, **details: str | int | bool) -> ModelError:
    category = MODEL_CODES.get(code) or COMMON_CODES[code]
    return ModelError(make_error(code, message, category=category, **({"details": details} if details else {})))
