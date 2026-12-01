"""Layout analysis route (contract 3.6 `layout_analysis`): the registered document parser through the model
gateway (`TaskType.layout_analysis`, decision rules and data policy of 1.10/1.7). The raw parser result is the
attempt's raw output (3.8 `raw_output_key`); the caller stores it so a retried job does not call again.

No usable parser (1.10 rule 4): no gateway, or the gateway's decision finds no model that passes rule 2 for the
document (none registered or set as default, disabled or unfit, or an external one under `external_transfer =
denied`) or the model cannot be built from its settings or credential. The first pass then reads text and
tables only (`PARSER_UNAVAILABLE_WARNING`). A provider that exists but fails or times out
(`DEPENDENCY_UNAVAILABLE`, `DEADLINE_EXCEEDED`) is transient, not this case.
"""
from pathlib import Path
from typing import Any

from indexer.contract.documents import Document
from indexer.contract.model_refs import TaskType
from indexer.ingestion.runtime import ModelInvoker
from indexer.model_gateway import ModelCall
from indexer.parsing.contracts import ParseRequest

# Stable, machine-readable warning in `DocumentProcessingState.quality_warnings` and `DocumentStatusView.warnings`.
PARSER_UNAVAILABLE_WARNING = "parser_unavailable_text_and_tables_only"
# Gateway error codes of a parser that cannot be used for the document (decision rules 2-4, model construction).
NO_PARSER_CODES = frozenset({"MODEL_UNAVAILABLE", "MODEL_NOT_FOUND", "MODEL_TYPE_MISMATCH",
                             "EXTERNAL_PROCESSING_DISABLED"})


def layout_call(document: Document) -> ModelCall:
    return ModelCall(task_type=TaskType.LAYOUT_ANALYSIS, data_policy=document.data_policy,
                     source_document_ids=(document.document_id,), document_selection=document.model_selection,
                     phase="processing")


def error_code(error: Exception) -> str | None:
    """The contract error code a gateway error carries (`ModelError.error`, 1.8), else None."""
    contract_error = getattr(error, "error", None)
    return getattr(contract_error, "code", None) if contract_error is not None else None


def parser_available(gateway: ModelInvoker | None, document: Document) -> bool:
    """Whether the gateway can decide a parser for the document now, without calling it. A transient
    condition (open circuit breaker) counts as available."""
    if gateway is None:
        return False
    try:
        gateway.decide(layout_call(document))
    except Exception as error:  # gateway errors carry the contract `Error`
        if error_code(error) is None:
            raise
        return error_code(error) not in NO_PARSER_CODES
    return True


def parse_layout(gateway: ModelInvoker, document: Document, path: Path, page_count: int | None, *,
                 timeout_seconds: float | None = None) -> dict[str, Any]:
    request = ParseRequest(path, path.suffix.lstrip(".").lower(), page_count=page_count,
                           timeout_seconds=timeout_seconds)
    result = gateway.invoke(layout_call(document), lambda adapter: adapter.parser().parse(request))
    parsed = result.value
    return {"provider": parsed.provider, "elements": list(parsed.elements), "failed": sorted(parsed.failed),
            "unavailable": sorted(set(parsed.unavailable) | set(parsed.terminal_unavailable)),
            "incomplete": bool(parsed.incomplete), "model": result.usage.to_contract()}
