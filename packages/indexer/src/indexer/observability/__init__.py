"""Observability (plan F-11): structured log fields and the redaction guard."""
from indexer.observability.structured_log import (
    ContextFilter,
    StructuredFormatter,
    current_context,
    log_context,
    log_event,
    redact,
)

__all__ = ["ContextFilter", "StructuredFormatter", "current_context", "log_context", "log_event", "redact"]
