"""Structured logging minimum (plan F-11; contract 1.10/10.2 no credentials in logs, 4.7 no raw text).

- `log_context(request_id=..., run_id=..., document_id=..., job_id=...)` binds correlation fields for the
  current request or task; `ContextFilter` adds them to every log record. The API's `X-Request-ID`
  becomes `request_id`.
- `redact()` is the guard for structured fields: values under secret-like keys become `[REDACTED]`, long
  strings become `[TEXT len=N]` so document or question text does not reach logs. `log_event()` and
  `StructuredFormatter` apply it.
- Metrics products are undecided (plan F-11 확인 필요); run records stay with `RunStore` (F-09).
"""
import json
import logging
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

CONTEXT_FIELDS = ("request_id", "run_id", "document_id", "job_id")
MAX_TEXT = 200
REDACTED = "[REDACTED]"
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


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    """Log one structured event. Field values pass the redaction guard; correlation fields are added."""
    logger.log(level, event, extra={"event": event, "fields": redact(fields)})


class StructuredFormatter(logging.Formatter):
    """One JSON object per record: time, level, logger, message, correlation fields and event fields.
    Only the message template is written, never its formatted arguments (they may carry content), and
    exceptions are reduced to their type."""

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
        if isinstance(fields, Mapping):
            payload["fields"] = redact(fields)
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=False, default=str)
