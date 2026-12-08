"""PDF pages read locally (contract 3.6 `native_extraction` of the text layer) and the inputs the layout route
sends out for the parts a parser has to read (`routes.layout`).

`read_pdf` makes one pass over each page's content stream (pypdf's text extraction with operator visitors). In the
order the page draws them it gives
- the text layer: one `paragraph` element per stretch of text between two images drawn on the page
  (`pdf_text_layer`, as before one per page when the page draws no image). Text drawn invisible (render mode 3) is
  kept apart and marked `_ocr_layer`: it is an OCR layer laid over a picture, not text the page shows, so the layout
  route never takes it for the page's digital text (it still goes to the security assessment, and it is the page's
  text when no parser reads it);
- each image XObject the page draws itself: an `image` element at its box (normalized, top-left origin) with its
  identity (`_asset_id`, `image_identity`) and its XObject name (`_pdf_image`). An image under `MIN_IMAGE_PIXELS` on a
  side cannot hold readable content and is marked `_image_suppressed`.
Per readable page `notes.pdf_pages` says which images cannot be placed (`unplaced`: drawn inside a form XObject,
inline images, or a box that cannot be read) and whether the page is rotated. Placed images are taken only from the page's
own stream: pypdf restarts the matrix inside form XObjects, so their positions would be wrong. `notes.image_pages`
lists the pages whose resources hold image objects (their content is not assessed at upload, 3.13).

Nothing here estimates what the page does not state: text elements carry no box (the text layer gives positions,
not extents), and image boxes are the drawn image's own matrix.
"""
import hashlib
import io
import json
import logging
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.errors import DependencyError, PdfReadError, PyPdfError
from pypdf.generic import ArrayObject, ContentStream, DictionaryObject, NameObject, StreamObject

from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import FailureReason, UserAction
from indexer.ingestion.failures import DocumentFailed

LOG = logging.getLogger("indexer.ingestion.pdf_pages")
MIN_IMAGE_PIXELS = 16
# A page or image pypdf cannot read: a missing decoder (JBIG2, JPX), an unsupported filter, a decoding limit.
PAGE_ERRORS = (PyPdfError, DependencyError, NotImplementedError, OSError, ValueError, KeyError, TypeError,
               AttributeError, IndexError)


def _xobjects(resources: Any) -> dict[str, DictionaryObject]:
    resources = resources.get_object() if resources is not None else None
    objects = resources.get("/XObject") if isinstance(resources, DictionaryObject) else None
    objects = objects.get_object() if objects is not None else None
    if not isinstance(objects, DictionaryObject):
        return {}
    return {str(name): item.get_object() for name, item in objects.items()
            if isinstance(item.get_object(), DictionaryObject)}


def _holds_images(xobject: DictionaryObject, depth: int = 0) -> bool:
    """A form XObject drawing images (itself or through nested forms)."""
    if depth > 8:
        return True  # a nesting this deep is not followed: its images count as unplaced
    for item in _xobjects(xobject.get("/Resources")).values():
        if item.get("/Subtype") == "/Image" or (item.get("/Subtype") == "/Form" and _holds_images(item, depth + 1)):
            return True
    return False


def _box(matrix: list[float], page_box) -> list[dict[str, float]] | None:
    """The image's box on the page (the unit square through the current matrix), normalized to the crop box
    with the origin at the top left; None when it does not cover any area of the page."""
    left, bottom, right, top = (float(value) for value in (page_box.left, page_box.bottom, page_box.right,
                                                            page_box.top))
    width, height = right - left, top - bottom
    if width <= 0 or height <= 0:
        return None
    a, b, c, d, e, f = (float(value) for value in matrix)
    points = [(e + a * u + c * v, f + b * u + d * v) for u, v in ((0, 0), (1, 0), (0, 1), (1, 1))]
    xs = [min(max((x - left) / width, 0.0), 1.0) for x, _ in points]
    ys = [min(max((top - y) / height, 0.0), 1.0) for _, y in points]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    if x1 <= x0 or y1 <= y0:
        return None
    return [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}]


# The image dictionary entries that change the picture its stream decodes to.
_DECODING_KEYS = ("/Width", "/Height", "/ColorSpace", "/BitsPerComponent", "/Decode", "/DecodeParms", "/Filter",
                  "/ImageMask", "/Mask", "/SMask", "/Intent")


def _canonical(value: Any, depth: int = 0) -> Any:
    """A PDF value as plain data, indirect references followed: the same content gives the same value in any read
    of the file (a reference's object number does not count). A stream counts by its stored bytes and dictionary."""
    value = value.get_object() if hasattr(value, "get_object") else value
    if depth > 8:
        return "…"
    if isinstance(value, StreamObject):
        return {"stream": hashlib.sha256(value._data or b"").hexdigest(),
                "entries": {str(key): _canonical(item, depth + 1) for key, item in value.items() if key != "/Length"}}
    if isinstance(value, DictionaryObject):
        return {str(key): _canonical(item, depth + 1) for key, item in value.items()}
    if isinstance(value, ArrayObject):
        return [_canonical(item, depth + 1) for item in value]
    return str(value)


def image_identity(image: StreamObject) -> str:
    """What makes two image XObjects the same picture: their stored bytes (nothing is decoded at upload, so a scan's
    JBIG2 image needs no decoder) and the entries that decide how those bytes decode (size, color space, depth,
    decode array and parameters, filters, masks)."""
    parts = {"stream": hashlib.sha256(image._data or b"").hexdigest(),
             **{key: _canonical(image[key]) for key in _DECODING_KEYS if key in image}}
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class _PageReader:
    """One page's elements and notes (module doc). `digests` is shared by the pages of a document, so an image
    drawn on many pages is hashed once."""

    def __init__(self, number: int, page, digests: dict[int, str]):
        self.number, self.page, self.digests = number, page, digests
        xobjects = _xobjects(page.get("/Resources"))
        self.images = {name: item for name, item in xobjects.items() if item.get("/Subtype") == "/Image"}
        self.unplaced = any(item.get("/Subtype") == "/Form" and _holds_images(item) for item in xobjects.values())
        self.elements: list[dict[str, Any]] = []
        self.text: list[str] = []  # visible text: what the page shows
        self.hidden: list[str] = []  # text drawn invisible (render mode 3): an OCR layer laid over a picture
        self.modes = [0]  # text render mode, saved and restored with the graphics state
        self.shown: set[int] = set()  # render modes of the text shown since pypdf last handed text over

    def _digest(self, image: DictionaryObject) -> str:
        reference = getattr(image.indirect_reference, "idnum", None)
        if reference is not None and reference in self.digests:
            return self.digests[reference]
        digest = image_identity(image)
        if reference is not None:
            self.digests[reference] = digest
        return digest

    def _flush(self) -> None:
        for parts, extra in ((self.text, {}), (self.hidden, {"_ocr_layer": True})):
            text = "".join(parts).strip()
            parts.clear()
            if text:
                self.elements.append({"page": self.number, "category": "paragraph",
                                      "content": {"text": text, "html": ""}, "_origin": "pdf_text_layer", **extra})

    def _text(self, fragment: str, *_) -> None:
        """Text pypdf hands over, filed by how it was drawn: invisible only when every show since the last hand-over
        was invisible (a mixed stretch counts as visible, so no shown text is ever filed away)."""
        (self.hidden if self.shown == {3} else self.text).append(fragment)
        self.shown.clear()

    def _operator(self, operator: bytes, operands: list, matrix: list[float], _text_matrix) -> None:
        if operator == b"q":
            self.modes.append(self.modes[-1])
        elif operator == b"Q" and len(self.modes) > 1:
            self.modes.pop()
        elif operator == b"Tr" and operands:
            self.modes[-1] = int(operands[0])
        elif operator in (b"Tj", b"TJ", b"'", b'"'):
            self.shown.add(self.modes[-1])
        elif operator == b"INLINE IMAGE":
            self.unplaced = True
        elif operator == b"Do" and operands and str(operands[0]) in self.images:
            name = str(operands[0])
            image = self.images[name]
            box = _box(matrix, self.page.cropbox)
            if box is None:
                self.unplaced = True
                return
            self._flush()
            element = {"page": self.number, "category": "image", "content": {"text": "", "html": ""},
                       "coordinates": box, "_origin": "native_image", "_asset_id": self._digest(image),
                       "_pdf_image": name}
            if min(int(image.get("/Width", 0)), int(image.get("/Height", 0))) < MIN_IMAGE_PIXELS:
                element["_image_suppressed"] = True
            self.elements.append(element)

    def read(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        self.page.extract_text(visitor_operand_before=self._operator, visitor_text=self._text)
        self._flush()
        rotation = int(self.page.get("/Rotate", 0) or 0) % 360
        return self.elements, {"page": self.number, "unplaced": self.unplaced, "rotated": rotation != 0}


def read_pdf(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Elements and notes of the PDF (module doc). A page pypdf cannot read is left out of both: the layout
    route reads it whole, and the upload assessment leaves it unconfirmed."""
    elements: list[dict[str, Any]] = []
    pages: list[dict[str, Any]] = []
    image_pages: list[int] = []
    digests: dict[int, str] = {}
    try:
        with path.open("rb") as stream:
            for number, page in enumerate(PdfReader(stream).pages, 1):
                try:
                    reader = _PageReader(number, page, digests)
                    page_elements, notes = reader.read()
                except PAGE_ERRORS:
                    LOG.warning("pdf page %s could not be read locally", number)
                    continue
                elements += page_elements
                pages.append(notes)
                if reader.images or notes["unplaced"]:  # drawn or not: what the resources hold is not assessed
                    image_pages.append(number)
    except (PdfReadError, OSError, ValueError) as error:
        raise DocumentFailed(FailureReason.CORRUPTED,
                             make_error("INVALID_DOCUMENT", "PDF를 읽을 수 없습니다.",
                                        category=ErrorCategory.INVALID_REQUEST),
                             UserAction.CONVERT_FORMAT) from error
    return elements, {"image_pages": sorted(image_pages), "pdf_pages": pages}


def _drawn_only(page) -> None:
    """Keep in the page's resources only the XObjects its own stream draws. Pages often share one resource dictionary
    holding every image of the document; copied as it is, each unit would carry them all. A form a kept XObject is
    keeps its own resources whole."""
    resources = page.get("/Resources")
    resources = resources.get_object() if resources is not None else None
    objects = resources.get("/XObject") if isinstance(resources, DictionaryObject) else None
    if objects is None:
        return
    drawn = {str(operands[0]) for operands, operator in ContentStream(page.get_contents(), page.pdf).operations
             if operator == b"Do" and operands} if page.get_contents() is not None else set()
    kept = DictionaryObject({name: item for name, item in objects.get_object().items() if str(name) in drawn})
    if any(item.get_object().get("/Subtype") == "/Form" and "/Resources" not in item.get_object()
           for item in kept.values()):
        return  # a form without resources of its own draws with the page's: they all stay
    page[NameObject("/Resources")] = DictionaryObject({**resources, NameObject("/XObject"): kept})


def pages_pdf(path: Path, pages: tuple[int, ...]) -> bytes:
    """A PDF of the given source pages, in that order (the input of one layout unit), each carrying only the
    XObjects it draws (`_drawn_only`)."""
    writer = PdfWriter()
    with path.open("rb") as stream:
        reader = PdfReader(stream)
        for number in pages:
            page = reader.pages[number - 1]
            _drawn_only(page)  # on this read of the file only
            writer.add_page(page)
        buffer = io.BytesIO()
        writer.write(buffer)
    return buffer.getvalue()


def page_image(path: Path, page: int, name: str) -> tuple[bytes, str]:
    """The image XObject `name` of a page, as stored in the PDF (its encoded form when pypdf keeps one, else a
    lossless PNG), with its file suffix."""
    with path.open("rb") as stream:
        image = PdfReader(stream).pages[page - 1].images[name]
        return image.data, Path(image.name).suffix.lstrip(".").lower()
