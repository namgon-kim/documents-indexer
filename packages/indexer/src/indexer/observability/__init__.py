"""Observability (plan F-11): structured log fields and the redaction guard."""
from indexer.observability.structured_log import (
    MAX_TEXT,
    ContextFilter,
    StructuredFormatter,
    configure_logging,
    current_context,
    install,
    log_context,
    log_event,
    redact,
)

__all__ = ["MAX_TEXT", "ContextFilter", "StructuredFormatter", "configure_logging", "current_context", "install",
           "log_context", "log_event", "redact"]
