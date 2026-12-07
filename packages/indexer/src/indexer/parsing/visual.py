"""What a parser read inside one image, as elements of the document that holds the image (DOCX/PPTX/HWP images
through `NativeExtractor`, PDF images through the layout route)."""
from collections.abc import Callable, Iterable, Mapping
from typing import Any


def figure_reading(parsed: Iterable[Mapping[str, Any]], *, visual_id: str, asset_id: str,
                   place: Callable[[Mapping[str, Any]], dict[str, Any]]) -> list[dict[str, Any]]:
    """The parser elements that carry text, as `visual_analysis` elements tied to the image (`_visual_id`,
    `_asset_id`) and placed by `place` (unit and position of each element in the document). A heading inside an
    image is the image's own title, not a section of the document: it becomes a paragraph."""
    reading = []
    for item in parsed:
        content = item.get("content") or {}
        if not (content.get("text") or content.get("html")):
            continue
        category = item.get("category", "figure")
        if category == "heading":
            category, content = "paragraph", {**content, "html": ""}
        reading.append({**place(item), "category": category, "content": content, "_origin": "visual_analysis",
                        "_asset_id": asset_id, "_visual_id": visual_id})
    return reading
