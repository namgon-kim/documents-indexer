"""The pictures of an Office or HWP document, as one flow from the source to the OCR (issue #55; contract 3.6).

    identify (who is each picture)  →  select (which to read, in the plan's order)  →  obtain (their bytes)  →
    prepare (what the OCR is given, `prepare_for_analysis`)  →  read (the plan's results)

Each step decides its own thing and nothing else, and none repeats another's decision:

- *identify* (here): a picture is known by what the source says of it, never by where two readings happen to put it.
  The local reading (`routes.local`) is made from a view of the package whose image data is replaced by a placeholder
  that carries the digest and size of the payload it replaced, so a picture of an Office package is known by its
  content (`_source_ref = sha256:<digest>`) without reading the source again; so is a picture drawn by a streamed
  sheet. An HWP or HWPX picture is known by the entry that holds it (`hwp:`, `hwpx:`), which a second read of the
  same source names the same way. A picture the source says nothing of is not identified: for good.
- *select* and *prepare* (the plan's run, `workers.layout_run`): in the plan's order, whether the bytes can be given to
  the OCR is decided on the bytes themselves, and only the pictures that can count against the limit on how many are sent.
- *obtain* (here, `fetch`): the bytes of the pictures about to be read, from the source as it is. A failure to read the
  source now says nothing of the pictures: it is `PicturesUnavailable`, which the run treats as the attempt's and
  tries again, never as a picture that cannot be read.
"""
import logging
import zipfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from indexer.contract.documents import DocumentFormat
from indexer.contracts import IndexerError
from indexer.ingestion.routes.local import LocalContent
from indexer.parsing.native_documents import (
    MAX_IMAGE_BYTES,
    NativeExtractor,
    sniffed_format,
)

LOG = logging.getLogger("indexer.ingestion.native_images")


def is_image(element: Mapping[str, Any]) -> bool:
    """A picture of the source (an XLSX chart preview is drawn by this system, not a picture of the source)."""
    return element.get("_origin") == "native_image" and not element.get("_image_is_preview")


def image_index(element: Mapping[str, Any]) -> int:
    """The picture's order among the images of the reading (`NativeExtractor`: `image-N`)."""
    return int(str(element["_visual_id"]).removeprefix("image-"))


_OFFICE_PACKAGES = frozenset({DocumentFormat.DOCX, DocumentFormat.PPTX, DocumentFormat.XLSX})


class PicturesUnavailable(Exception):
    """The source could not be read again just now (this attempt's condition, not a property of any picture)."""


@dataclass(frozen=True)
class NativeImage:
    """A picture and who it is: the reference the source gives it (`_source_ref`, what the local reading and a later
    reading of the same source both name it by), its digest, format and size. The order in which a reading met it is
    no part of this: it is how a reading numbers its pictures, and two readings number them differently."""
    ref: str
    digest: str
    suffix: str
    size: int

    def to_json(self) -> dict[str, Any]:
        return {"ref": self.ref, "digest": self.digest, "suffix": self.suffix, "size": self.size}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "NativeImage":
        return cls(data["ref"], data["digest"], data["suffix"], data["size"])


@dataclass
class NativeImages:
    """The identified pictures of a document, and the bytes of the ones fetched for the next calls (by digest)."""
    images: list[NativeImage] = field(default_factory=list)
    data: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    oversize: set[str] = field(default_factory=set)  # fetched pictures over the size of one picture (no bytes kept)

    def by_ref(self) -> dict[str, NativeImage]:
        return {image.ref: image for image in self.images}


def local_images(content: LocalContent) -> list[Mapping[str, Any]]:
    return [element for element in content.elements if is_image(element)]


def _package_media(path: Path, wanted: Sequence[str]) -> tuple[dict[str, tuple[bytes, str]], set[str]]:
    """The payloads of the `wanted` pictures of an Office package, taken from the package's media parts themselves:
    what the structural reader can decode, or a sheet is read as a stream, decides nothing of which pictures there are
    or of their bytes. In the order asked (the plan's): the first is held before the ones after it, so when the limits
    on how much is held at once are reached it is the later ones that are left for the next ask."""
    from indexer.parsing.native_documents import MAX_IMAGES, MAX_IMAGES_BYTES
    from indexer.parsing.office_text_package import image_parts
    from indexer.parsing.xlsx_pictures import digest_of

    data: dict[str, tuple[bytes, str]] = {}
    oversize: set[str] = set()
    held = 0
    with zipfile.ZipFile(path) as archive:
        part_of: dict[str, tuple[str, int]] = {}
        for name in sorted(image_parts(archive)):
            digest, size = digest_of(archive, name)
            part_of.setdefault(digest, (name, size))
        for digest in dict.fromkeys(wanted):
            name, size = part_of.get(digest, (None, 0))
            if name is None:
                continue
            if size > MAX_IMAGE_BYTES:
                oversize.add(digest)
            elif len(data) < MAX_IMAGES and held + size <= MAX_IMAGES_BYTES:
                payload = archive.read(name)
                data[digest] = (payload, sniffed_format(payload) or Path(name).suffix.lstrip("."))
                held += size
    return data, oversize


def _second_read(path: Path, document_format: DocumentFormat, wanted: Collection[str] | None
                 ) -> tuple[dict[str, Mapping[str, Any]], NativeExtractor]:
    """The source read as it is: what it says of each picture by reference, and the bytes of the `wanted` ones.
    Raises `PicturesUnavailable` when the source cannot be read now."""
    found: dict[str, Mapping[str, Any]] = {}
    extractor = NativeExtractor(None, "native_text", keep_images=True, wanted=None if wanted is None else list(wanted))
    try:
        for element in extractor.extract(path, document_format.value).elements:
            if is_image(element) and element.get("_source_ref") and element.get("_asset_id"):
                found.setdefault(element["_source_ref"], element)
    except (IndexerError, OSError, zipfile.BadZipFile, KeyError, ValueError, IndexError,
            ElementTree.ParseError) as error:
        raise PicturesUnavailable(getattr(error, "code", type(error).__name__)) from error
    return found, extractor


def identify(path: Path, document_format: DocumentFormat, content: LocalContent) -> list[NativeImage]:
    """Who each picture of `content` is. A picture the source names by its content (an Office package's, a streamed
    sheet's) needs no second read; an HWP or HWPX one is named by the source's own entry, which a second read gives.
    A picture the source says nothing of is not in the answer. Raises `PicturesUnavailable` when the second read is
    needed and the source cannot be read now (the identification is then not made, not made negative)."""
    pictures = local_images(content)
    found = _second_read(path, document_format, set())[0] if any(
        not str(item.get("_source_ref") or "sha256:").startswith("sha256:") for item in pictures) else {}
    identified: dict[str, NativeImage] = {}
    for local in pictures:
        reference = local.get("_source_ref")
        if not reference:
            continue
        if reference.startswith("sha256:"):
            digest, size, suffix = reference.removeprefix("sha256:"), local.get("_image_bytes"), local.get("_image_format")
        elif reference in found:
            again = found[reference]
            digest, size, suffix = again["_asset_id"], again["_image_bytes"], again["_image_format"]
        else:
            continue  # the second read gave this entry no picture: the source cannot be asked who it is
        if size is not None:
            identified.setdefault(reference, NativeImage(reference, digest, suffix or "", size))
    return list(identified.values())


def fetch(path: Path, document_format: DocumentFormat, wanted: Collection[str]
          ) -> tuple[dict[str, tuple[bytes, str]], set[str]]:
    """The bytes (and the format their own signature names) of the `wanted` pictures, from the source as it is, within
    the limits on how many and how much are held at once. Raises `PicturesUnavailable` when the source cannot be read
    now. The second answer names the pictures over the size of one picture, whose bytes are not kept; a digest in neither
    is one the source gave no bytes for."""
    if document_format in _OFFICE_PACKAGES:  # named by their content: taken from the package's media parts
        try:
            return _package_media(path, wanted)
        except (OSError, zipfile.BadZipFile, KeyError, ValueError, ElementTree.ParseError) as error:
            raise PicturesUnavailable(type(error).__name__) from error
    extractor = _second_read(path, document_format, wanted)[1]
    return dict(extractor.assets), set(extractor.oversize)


def distinct(images: Sequence[NativeImage]) -> list[NativeImage]:
    """One picture per digest, in the order they first appear."""
    seen: dict[str, NativeImage] = {}
    for image in images:
        seen.setdefault(image.digest, image)
    return list(seen.values())
