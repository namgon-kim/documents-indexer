"""What a model is given of a `query`/`calculate` result, kept apart from the stored result (contract 6.2, 6.5, 9.4;
plan A-01 `ModelView` 크기 맞춤, A-08).

The tool's `ModelView` content caps groups, buckets and rows (`tools.query.VIEW_ROWS`); the agent's own reading of
a result is the full immutable saved output (`full_content`): claims are verified against it and the answer model
gets as much of it as its input budget holds (`fit`). Whatever part is left out is recorded in the model input
(`truncated`: shown and total counts per part, the excerpt or values cut), so neither the model nor the code treats
a partial view as the whole result.
"""
import json
from typing import Any

PARTS = ("groups", "buckets", "rows")


def size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))


def full_content(view: dict[str, Any], output: dict[str, Any] | None, names: dict[int, str]) -> dict[str, Any]:
    """The view content with every group, bucket and row of the saved `QueryResult` output (`names`: column
    ordinal → name for rows)."""
    content = dict(view)
    if not output:
        return content
    for part in ("groups", "buckets"):
        if output.get(part) is not None:
            content[part] = list(output[part])
    if output.get("rows") is not None:
        content["rows"] = [{"source_row": row["source_row"],
                            **{names.get(int(ordinal), str(ordinal)): value.get("raw")
                               for ordinal, value in row["values"].items()}}
                           for row in output["rows"] if isinstance(row, dict) and "values" in row]
    return content


def fit(item: dict[str, Any], room: int) -> dict[str, Any] | None:
    """`item` (with its `result`) within `room` bytes: list parts of the result are shortened from the end (the
    largest prefix that fits) and recorded in `item["truncated"]`; None when not even the item without its list
    parts fits."""
    if size(item) <= room:
        return item
    result = item.get("result") or {}
    parts = {part: list(result[part]) for part in PARTS if isinstance(result.get(part), list) and result[part]}
    if not parts:
        return None
    shown = {part: 0 for part in parts}

    def build(counts: dict[str, int]) -> dict[str, Any]:
        trimmed = {**result, **{part: parts[part][:counts[part]] for part in parts}}
        truncated = {part: {"shown": counts[part], "total": len(parts[part])} for part in parts
                     if counts[part] < len(parts[part])}
        return {**item, "result": trimmed, "truncated": {**item.get("truncated", {}), **truncated}}

    if size(build(shown)) > room:
        return None
    for part, values in parts.items():  # grow each part as far as it fits, in order
        low, high = 0, len(values)
        while low < high:
            middle = (low + high + 1) // 2
            if size(build({**shown, part: middle})) <= room:
                low = middle
            else:
                high = middle - 1
        shown[part] = low
    return build(shown)
