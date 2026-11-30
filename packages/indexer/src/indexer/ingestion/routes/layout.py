"""Layout analysis route (contract 3.6 `layout_analysis`): the registered document parser through the model
gateway (`TaskType.layout_analysis`, decision rules and data policy of 1.10/1.7). The raw parser result is the
attempt's raw output (3.8 `raw_output_key`); the caller stores it so a retried job does not call again.
"""
from pathlib import Path
from typing import Any

from indexer.contract.documents import Document
from indexer.contract.model_refs import TaskType
from indexer.ingestion.runtime import ModelInvoker
from indexer.model_gateway import ModelCall
from indexer.parsing.contracts import ParseRequest


def parse_layout(gateway: ModelInvoker, document: Document, path: Path, page_count: int | None, *,
                 timeout_seconds: float | None = None) -> dict[str, Any]:
    call = ModelCall(task_type=TaskType.LAYOUT_ANALYSIS, data_policy=document.data_policy,
                     source_document_ids=(document.document_id,),
                     document_selection=document.model_selection, phase="processing")
    request = ParseRequest(path, path.suffix.lstrip(".").lower(), page_count=page_count,
                           timeout_seconds=timeout_seconds)
    result = gateway.invoke(call, lambda adapter: adapter.parser().parse(request))
    parsed = result.value
    return {"provider": parsed.provider, "elements": list(parsed.elements), "failed": sorted(parsed.failed),
            "unavailable": sorted(set(parsed.unavailable) | set(parsed.terminal_unavailable)),
            "incomplete": bool(parsed.incomplete), "model": result.usage.to_contract()}
