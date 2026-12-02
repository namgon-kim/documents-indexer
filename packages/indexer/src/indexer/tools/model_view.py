"""`ModelView` (6.2): what the model sees of a tool result, within a UTF-8 byte budget.

Items keep their order; when the view does not fit, long text fields of the item that overflows are shortened
(binary search on the serialized size) and the remaining items are left out, with `truncated = true` so the model
knows exceptions or conditions may be missing and can `read` the range again. Routes, providers, detection
signals and source formats are never part of the view; document content is data, not instructions.
"""
import json
from typing import Any

from indexer.contract.tools import ModelView, ModelViewItem, ModelViewPerformed, ToolResult
from indexer.contract.values import Origin, QualityStatus
from indexer.tools.common import Item

TEXT_FIELDS = ("excerpt", "text")


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))


def summary_of(result: ToolResult, shown: int, total: int) -> str:
    performed = result.performed
    parts = [f"{result.tool.value} {result.outcome.value}", f"method={performed.method.value}",
             f"items={shown}" + (f"/{total}" if shown != total else ""), f"exhaustive={str(performed.exhaustive).lower()}"]
    if performed.continuation.has_more:
        parts.append("more results available (continue with the cursor)")
    if performed.unprocessed_ranges:
        parts.append(f"unprocessed ranges={len(performed.unprocessed_ranges)}")
    if result.error is not None:
        parts.append(f"error={result.error.code}: {result.error.message}")
    return "; ".join(parts)


def _view_item(ref: str, item: Item) -> ModelViewItem:
    evidence = item.evidence
    element_refs = []
    if evidence is not None:
        if evidence.element_ref is not None:
            element_refs = [evidence.element_ref]
        else:
            element_refs = [inner.element_ref for inner in evidence.inputs or () if inner.element_ref is not None]
    origin = evidence.provenance.origin if evidence is not None else Origin.SOURCE
    quality = evidence.quality_status if evidence is not None else QualityStatus.ACCEPTED
    return ModelViewItem(item_ref=ref, element_refs=element_refs, origin=origin, confidence=item.confidence,
                         quality_status=quality, generated=item.generated, content=item.content)


def _shrunk(item: ModelViewItem, room: int) -> ModelViewItem | None:
    """The item with its text fields cut so that it fits in `room` bytes, or None."""
    texts = {key: item.content[key] for key in TEXT_FIELDS if isinstance(item.content.get(key), str)}
    if not texts:
        return None
    low, high, best = 0, max(len(text) for text in texts.values()), None
    while low <= high:
        middle = (low + high) // 2
        content = {**item.content, **{key: text[:middle] + "…" for key, text in texts.items()}}
        candidate = item.model_copy(update={"content": content})
        if _size(candidate.to_contract()) <= room:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    return best


def build_model_view(result: ToolResult, items: list[tuple[str, Item]], budget_bytes: int) -> ModelView:
    views = [_view_item(ref, item) for ref, item in items]
    performed = result.performed
    head = ModelView(tool_call_id=result.tool_call_id, tool=result.tool, outcome=result.outcome,
                     performed=ModelViewPerformed(method=performed.method, exhaustive=performed.exhaustive,
                                                  has_more=performed.continuation.has_more,
                                                  unprocessed=bool(performed.unprocessed_ranges)),
                     summary=summary_of(result, len(views), len(views)), items=[], truncated=False)
    used, kept, truncated = _size(head.to_contract()), [], False
    for view in views:
        size = _size(view.to_contract())
        if used + size <= budget_bytes:
            kept.append(view)
            used += size
            continue
        truncated = True
        shrunk = _shrunk(view, budget_bytes - used)
        if shrunk is not None:
            kept.append(shrunk)
        break
    return head.model_copy(update={"items": kept, "truncated": truncated,
                                   "summary": summary_of(result, len(kept), len(views))})
