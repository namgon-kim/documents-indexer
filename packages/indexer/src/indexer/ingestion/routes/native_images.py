"""The images of an Office or HWP document, identified and kept for OCR (issue #55; contract 3.6 `native_extraction`).

The local reading of these formats (`routes.local`) is made from a view of the package whose image data is replaced by
a placeholder, so it never knows an image. The images are identified here, from the source as it is: a second read
by the same extractor (`NativeExtractor` with `keep_images`) that tells each image by the digest of its bytes. An
image of the local reading is the image of this one at the same place, in the same order: the two readings come from
one structure and differ only where a reader cannot decode an image the placeholder hides (an XLSX picture the
spreadsheet reader drops). An image this reading does not find at its place is not paired: it is not read, and the
gap says so, rather than another picture being read in its stead.

What is read is bounded as the images of a PDF are: one image over `MAX_IMAGE_BYTES`, or beyond the count or the
total size `MAX_IMAGES`/`MAX_IMAGES_BYTES` allow, is kept as its size only. It is an image left unprocessed, never a
failed document.
"""
import logging
import tempfile
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from indexer.contract.documents import DocumentFormat
from indexer.contracts import IndexerError
from indexer.ingestion.routes.local import LocalContent, streamed_sheets
from indexer.parsing.native_documents import NativeExtractor

LOG = logging.getLogger("indexer.ingestion.native_images")


def is_image(element: Mapping[str, Any]) -> bool:
    """A picture of the source (an XLSX chart preview is drawn by this system, not a picture of the source)."""
    return element.get("_origin") == "native_image" and not element.get("_image_is_preview")


def image_index(element: Mapping[str, Any]) -> int:
    """The picture's order among the images of the reading (`NativeExtractor`: `image-N`)."""
    return int(str(element["_visual_id"]).removeprefix("image-"))


def _key(element: Mapping[str, Any]) -> tuple:
    return (repr(element.get("source_location")), element.get("_container"))


@dataclass(frozen=True)
class NativeImage:
    """A picture paired with the one of the local reading: its digest, size, format, and `readable` — whether its
    bytes are kept for analysis (within the limits)."""
    index: int
    digest: str
    suffix: str
    size: int
    readable: bool

    def to_json(self) -> dict[str, Any]:
        return {"index": self.index, "digest": self.digest, "suffix": self.suffix, "size": self.size,
                "readable": self.readable}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "NativeImage":
        return cls(data["index"], data["digest"], data["suffix"], data["size"], data["readable"])


@dataclass
class NativeImages:
    """The pairing of a document's pictures with their identity, and the bytes of the readable ones (by digest;
    empty when only the pairing was restored)."""
    images: list[NativeImage] = field(default_factory=list)
    data: dict[str, tuple[bytes, str]] = field(default_factory=dict)

    def by_index(self) -> dict[int, NativeImage]:
        return {image.index: image for image in self.images}


def local_images(content: LocalContent) -> list[Mapping[str, Any]]:
    return [element for element in content.elements if is_image(element)]


@contextmanager
def _as_read_locally(path: Path, document_format: DocumentFormat) -> Iterator[Path]:
    """The file the local reading gave the extractor: the source itself, except an XLSX whose sheets beyond the
    direct-extraction limits were read as streams, which the extractor was given without (`routes.local._xlsx`) — their
    pictures are not among the ones the local reading placed."""
    if document_format != DocumentFormat.XLSX:
        yield path
        return
    from indexer.parsing.xlsx_stream import WorkbookStream, write_without_sheets

    with WorkbookStream(path) as book:
        large = streamed_sheets(book)
    if not large:
        yield path
        return
    with tempfile.TemporaryDirectory() as folder:
        rest = Path(folder) / "rest.xlsx"
        write_without_sheets(path, {part.target for part in large}, rest)
        yield rest


def read_native_images(path: Path, document_format: DocumentFormat, content: LocalContent) -> NativeImages:
    """Identify and keep the pictures of the source, paired with the ones of `content` (module doc). A source this
    reading cannot open pairs nothing: every picture is then left unread, none is guessed."""
    try:
        extractor = NativeExtractor(None, "native_text", keep_images=True)
        with _as_read_locally(path, document_format) as readable:
            elements = extractor.extract(readable, document_format.value).elements
    except IndexerError as error:
        LOG.warning("images of a %s source were not identified: %s", document_format.value, error.code)
        return NativeImages()
    except (zipfile.BadZipFile, KeyError, ValueError, IndexError, ElementTree.ParseError) as error:
        LOG.warning("images of a %s source were not identified: %s", document_format.value, type(error).__name__)
        return NativeImages()
    found = [element for element in elements if is_image(element)]
    paired: list[NativeImage] = []
    position = 0
    for local in local_images(content):
        # the next picture of this reading at the local one's place (one the source reader drops is passed over)
        at = next((index for index in range(position, len(found)) if _key(found[index]) == _key(local)), None)
        if at is None:
            continue
        position = at + 1
        element = found[at]
        digest = element["_asset_id"]
        if digest is not None:  # a picture whose bytes were not kept (over a limit) is not identified
            paired.append(NativeImage(image_index(local), digest, element["_image_format"], element["_image_bytes"],
                                      digest in extractor.assets))
    return NativeImages(paired, dict(extractor.assets))


def distinct(images: Sequence[NativeImage]) -> list[NativeImage]:
    """One picture per digest, in the order they first appear."""
    seen: dict[str, NativeImage] = {}
    for image in images:
        seen.setdefault(image.digest, image)
    return list(seen.values())
