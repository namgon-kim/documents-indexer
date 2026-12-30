"""What a parser read inside one image, as elements of the document that holds the image (DOCX/PPTX/HWP images
through `NativeExtractor`, PDF images through the layout route)."""
from collections.abc import Callable, Iterable, Mapping
from typing import Any


def figure_reading(parsed: Iterable[Mapping[str, Any]], *, visual_id: str, asset_id: str,
                   place: Callable[[Mapping[str, Any]], dict[str, Any]], page: bool = False
                   ) -> list[dict[str, Any]]:
    """The parser elements that carry text (of a page's picture, its figures too: they stand between its texts), as
    `visual_analysis` elements tied to the image (`_visual_id`, `_asset_id`) and placed by `place` (unit and position of each element in the document). A heading inside an
    image is the image's own title, not a section of the document: it becomes a paragraph.

    `page`: the picture is the whole page. Only then is what it says part of the page's flow (`_no_flow` otherwise);
    a heading rewritten here is not body text either."""
    reading = []
    for item in parsed:
        content = item.get("content") or {}
        if not (content.get("text") or content.get("html") or page and item.get("category") in ("figure", "chart")):
            continue
        category, flow = item.get("category", "figure"), page
        if category == "heading":
            category, content, flow = "paragraph", {**content, "html": ""}, False
        reading.append({**place(item), "category": category, "content": content, "_origin": "visual_analysis",
                        "_asset_id": asset_id, "_visual_id": visual_id, **({} if flow else {"_no_flow": True})})
    return reading
