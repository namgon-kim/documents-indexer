"""Structured logging minimum (plan F-11; contract 1.10/10.2 no credentials in logs, 4.7 no raw text).

- `log_context(request_id=..., run_id=..., document_id=..., job_id=...)` binds correlation fields for the
  current request or task; `ContextFilter` adds them to every log record. The API's `X-Request-ID`
  becomes `request_id`.
- `redact()` is the guard for structured fields: values under secret-like keys become `[REDACTED]`, long
  strings become `[TEXT len=N]` so document or question text does not reach logs. Values under keys whose text
  comes from outside and may quote that content at any length (`provider_message`) become `[TEXT]`. `log_event()` and
  `StructuredFormatter` apply it. Every call site logs through `log_event()`; every entry point installs the
  formatter with `configure_logging()`.
- Metrics products are undecided (plan F-11 확인 필요); run records stay with `RunStore` (F-09).
"""
import json
import logging
import re
import traceback
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

CONTEXT_FIELDS = ("request_id", "run_id", "document_id", "job_id")
MAX_TEXT = 200
REDACTED = "[REDACTED]"
WITHHELD_TEXT = "[TEXT]"
# A provider's own error message may quote the input it refused.
_QUOTING_KEYS = frozenset({"provider_message"})
# Server setting names that hold secrets (`settings.SECRET_FIELDS`) plus common credential key shapes.
SECRET_KEY = re.compile(
    r"(^|_)(api_?key|key|secret|password|passwd|token|authorization|credential|cookie|access_key|embed_secret)$",
    re.IGNORECASE)
_SAFE_KEYS = frozenset({"credential_ref", "settings_hash", "cache_key", "idempotency_key", "sort_key"})

_context: ContextVar[Mapping[str, str] | None] = ContextVar("indexer_log_context", default=None)


def _bound() -> Mapping[str, str]:
    return _context.get() or {}


@contextmanager
def log_context(**fields: str | None) -> Iterator[Mapping[str, str]]:
    unknown = set(fields) - set(CONTEXT_FIELDS)
    if unknown:
        raise ValueError(f"unknown log context fields: {sorted(unknown)}")
    merged = {**_bound(), **{key: str(value) for key, value in fields.items() if value is not None}}
    token = _context.set(merged)
    try:
        yield merged
    finally:
        _context.reset(token)


def current_context() -> Mapping[str, str]:
    return dict(_bound())


def is_secret_key(key: str) -> bool:
    return key not in _SAFE_KEYS and bool(SECRET_KEY.search(key))


def redact(value: Any, *, max_text: int = MAX_TEXT, key: str | None = None) -> Any:
    if key is not None and is_secret_key(key):
        return REDACTED
    if key in _QUOTING_KEYS and value is not None:
        return WITHHELD_TEXT
    if isinstance(value, Mapping):
        return {str(k): redact(v, max_text=max_text, key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact(item, max_text=max_text) for item in value]
    if isinstance(value, str):
        return value if len(value) <= max_text else f"[TEXT len={len(value)}]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(repr(value), max_text=max_text)


class ContextFilter(logging.Filter):
    """Adds the bound correlation fields to each record (absent fields are None)."""

    def filter(self, record: logging.LogRecord) -> bool:
        context = _bound()
        for name in CONTEXT_FIELDS:
            if not hasattr(record, name):
                setattr(record, name, context.get(name))
        return True


def install(handler: logging.Handler) -> logging.Handler:
    """Make the handler write the application's structured records: correlation fields and the redaction guard."""
    handler.setFormatter(StructuredFormatter())
    handler.addFilter(ContextFilter())
    return handler


def configure_logging(level: int = logging.INFO) -> None:
    """The process logging of every entry point (API, `ingest-worker`, `run-worker`, scripts): one structured record
    a line on stderr. A host that configured logging itself keeps its configuration."""
    if logging.getLogger().handlers:
        return
    logging.basicConfig(level=level, handlers=[install(logging.StreamHandler())])
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per HTTP request


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, *, exc_info: bool = False,
              **fields: Any) -> None:
    """Log one structured event. `event` is a fixed message; values go in `fields`, which pass the redaction guard.
    Correlation fields (`CONTEXT_FIELDS`) given here become the record's own; `exc_info` adds where the handled
    exception was raised. A None value is left out."""
    correlation = {name: str(fields.pop(name)) for name in CONTEXT_FIELDS if fields.get(name) is not None}
    values = {key: value for key, value in fields.items() if value is not None and key not in CONTEXT_FIELDS}
    logger.log(level, event, exc_info=exc_info, extra={"fields": redact(values), **correlation}, stacklevel=2)


def _raised_at(error: BaseException) -> dict[str, Any]:
    """An exception's type, the error code it carries (its contract `Error`'s, or its own `code`), and the file, line
    and function of each frame it passed through. Its message, the source lines and local values are left out: any of
    them may carry content."""
    code = getattr(getattr(error, "error", error), "code", None)
    return {"exception": type(error).__name__, **({"error_code": code} if isinstance(code, str) else {}),
            "stack": [f"{frame.f_code.co_filename}:{line} {frame.f_code.co_name}"
                      for frame, line in traceback.walk_tb(error.__traceback__)]}


class StructuredFormatter(logging.Formatter):
    """One JSON object per record: time, level, logger, message, correlation fields and event fields.
    Only the message template is written, never its formatted arguments (they may carry content). An exception is
    written as its type, code and stack frames, and those of the exceptions it came from (`_raised_at`)."""

    def format(self, record: logging.LogRecord) -> str:
        context = _bound()
        payload: dict[str, Any] = {"time": self.formatTime(record), "level": record.levelname,
                                   "logger": record.name,
                                   "message": redact(str(record.msg))}
        for name in CONTEXT_FIELDS:
            value = getattr(record, name, None) or context.get(name)
            if value:
                payload[name] = value
        fields = getattr(record, "fields", None)
        if isinstance(fields, Mapping) and fields:
            payload["fields"] = redact(fields)
        if record.exc_info and record.exc_info[1] is not None:
            error = record.exc_info[1]
            payload |= _raised_at(error)
            causes, seen = [], {id(error)}
            while (error := error.__cause__ or (None if error.__suppress_context__ else error.__context__)) is not None \
                    and id(error) not in seen:
                seen.add(id(error))
                causes.append(_raised_at(error))
            if causes:
                payload["causes"] = causes
        return json.dumps(payload, ensure_ascii=False, default=str)
