"""The original picture of a region (1.5, 10.2 `regions/{region_id}/image`), taken from the stored source on request.

Nothing is stored for it: the source is immutable and a region says where it is. A region of a PDF page or of an image
file is that page or image, cut to the region's box when it has one. A region read from a picture of an Office or HWP
document is that picture: the source is read again as the reading read it, and each picture's place gives the identity
of the regions read at it (`model_build.region_identity`).
"""
import io
import zipfile
from collections.abc import Sequence
from pathlib import Path

from PIL import Image, ImageOps

from indexer.contract.documents import DocumentFormat, reading_format
from indexer.contract.model import Element
from indexer.contract.regions import SourceUnit
from indexer.contract.values import BoundingBox, QualityStatus
from indexer.contracts import IndexerError
from indexer.element_types.identity import source_unit_id
from indexer.ingestion.formats import NATIVE_FORMATS
from indexer.ingestion.model_build import region_identity
from indexer.ingestion.parser_output import ParserOutput, UnitSpec, read_blocks
from indexer.ingestion.routes.local import read_local
from indexer.ingestion.routes.native_images import PicturesUnavailable, fetch, identify, is_image
from indexer.parsing.pdfium import PDFIUM_LOCK
from indexer.parsing.tiff_pages import png_on_white

IMAGE_FORMATS = frozenset({DocumentFormat.PNG, DocumentFormat.JPEG, DocumentFormat.TIFF})
PAGE_DPI = 150
MAX_PIXELS = 12_000_000


def may_show(document_format: DocumentFormat) -> bool:
    return (document_format == DocumentFormat.PDF
            or reading_format(document_format) in IMAGE_FORMATS | NATIVE_FORMATS)


def offers(document_format: DocumentFormat, quality: str) -> bool:
    """A picture goes with what a parser or OCR read (1.5). Text read from the source itself has none: in an Office or
    HWP document the only picture at its place is one it was not read from."""
    return quality != QualityStatus.ACCEPTED and may_show(document_format)


def render(path: Path, document_format: DocumentFormat, element: Element, region_id: str,
           units: Sequence[SourceUnit], occurrences: int) -> bytes | None:
    """The region as a PNG; None when the source holds no picture for it that can be drawn. `occurrences` bounds how
    many regions of one picture there can be (the elements of the generation). `path` is the file that is read
    (`conversion.readable_object`)."""
    document_format = reading_format(document_format)
    location = element.source_locations[0]
    try:
        if document_format == DocumentFormat.PDF:
            return _png(_page(path, location.page_number or 1), location.bbox)
        if document_format in IMAGE_FORMATS:
            with Image.open(path) as image:
                image.seek((location.page_number or 1) - 1)
                image.load()  # a TIFF turns itself on loading and drops its tag: the tag is read after it
                # A turned photo is shown upright. Its boxes are in the reader's orientation, which is not
                # recorded, so it is shown whole.
                if image.getexif().get(0x0112, 1) != 1:
                    return _png(ImageOps.exif_transpose(image), None)
                return _png(image, location.bbox)
        if document_format in NATIVE_FORMATS:
            data = _picture(path, document_format, element, region_id, units, occurrences)
            if data is not None:
                with Image.open(io.BytesIO(data)) as image:
                    image.load()
                    return _png(ImageOps.exif_transpose(image), None)
    except (OSError, ValueError, EOFError, KeyError, zipfile.BadZipFile, IndexerError, PicturesUnavailable,
            Image.DecompressionBombError):
        return None
    return None


def _page(path: Path, number: int) -> Image.Image:
    import pypdfium2

    try:
        with PDFIUM_LOCK:
            document = pypdfium2.PdfDocument(str(path))
            try:
                page = document[number - 1]
                width, height = page.get_size()
                scale = min(PAGE_DPI / 72, (MAX_PIXELS / max(width * height, 1)) ** 0.5)
                return page.render(scale=scale).to_pil()
            finally:
                document.close()
    except (pypdfium2.PdfiumError, IndexError) as error:
        raise ValueError("the page cannot be drawn") from error


def _png(image: Image.Image, box: BoundingBox | None) -> bytes:
    if box is not None:
        image = image.crop((int(box.x0 * image.width), int(box.y0 * image.height),
                            max(int(box.x1 * image.width), int(box.x0 * image.width) + 1),
                            max(int(box.y1 * image.height), int(box.y0 * image.height) + 1)))
    if image.width * image.height > MAX_PIXELS:
        image = image.copy()
        side = (MAX_PIXELS / (image.width * image.height)) ** 0.5
        image.thumbnail((max(int(image.width * side), 1), max(int(image.height * side), 1)))
    return png_on_white(image)


def _picture(path: Path, document_format: DocumentFormat, element: Element, region_id: str,
             units: Sequence[SourceUnit], occurrences: int) -> bytes | None:
    """The bytes of the picture of a native source the region was read at."""
    content = read_local(path, document_format)
    named = identify(path, document_format, content)
    by_ref = {image.ref: image for image in named}
    elements = [{**item, "_asset_id": by_ref[item["_source_ref"]].digest}
                if is_image(item) and item.get("_source_ref") in by_ref else item for item in content.elements]
    specs = [UnitSpec(unit.unit_kind, unit.ordinal, unit.label, unit.source_layer) for unit in units]
    document_id = element.document_id
    blocks = read_blocks(ParserOutput(document_id, document_format, content.provider, elements, units=specs))[1]
    at = element.source_locations[0].source_unit_id
    pictures = [(block.position, block.asset_id) for block in blocks if block.asset_id is not None
                and source_unit_id(document_id, block.unit.unit_kind, block.unit.ordinal) == at]
    for index in range(occurrences):
        for position, _ in pictures:
            if region_identity(at, position, index)[1] != region_id:
                continue
            # Which of the regions at one place came from which picture is not stored, and the source alone cannot
            # say: with different pictures there, none is shown.
            read = {digest for place, digest in pictures if place == position}
            if len(read) != 1:
                return None
            digest = read.pop()
            return fetch(path, document_format, [digest])[0].get(digest, (None, ""))[0]
    return None
