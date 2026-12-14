"""The images of an Office or HWP document, identified and kept for OCR (issue #55; contract 3.6 `native_extraction`).

A picture is identified by what the source itself says of it, never by where two readings of the source happen to
put it. The local reading (`routes.local`) is made from a view of the package whose image data is replaced by a
placeholder that carries the digest and size of the payload it replaced, so each picture of an Office package is known
by its content (`_source_ref = sha256:<digest>`). An HWP or HWPX picture is known by the entry of the source that holds
it (`hwp:`, `hwpx:`), which a second read of the same source names the same way. That second read
(`NativeExtractor` with `keep_images`) reads the source as it is and gives the digest, format and — for the pictures
wanted — the bytes. A picture whose source cannot be read again is identified all the same where its content says
who it is, and is then simply not readable.

What is read is bounded as the pictures of a PDF are, on the pictures to be read now: one over `MAX_IMAGE_BYTES`, or
beyond the count or total size `MAX_IMAGES`/`MAX_IMAGES_BYTES` allow, is kept as its size only. It is a picture left
unprocessed, never a failed document. Identifying every picture and choosing the ones to read are separate: a later
reprocess chooses among the pictures not read yet.
"""
import logging
import tempfile
import zipfile
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from indexer.contract.documents import DocumentFormat
from indexer.contracts import IndexerError
from indexer.ingestion.routes.local import LocalContent, streamed_sheets
from indexer.parsing.native_documents import (
    MAX_IMAGE_BYTES,
    NativeExtractor,
    prepare_for_analysis,
    sniffed_format,
)

LOG = logging.getLogger("indexer.ingestion.native_images")


def is_image(element: Mapping[str, Any]) -> bool:
    """A picture of the source (an XLSX chart preview is drawn by this system, not a picture of the source)."""
    return element.get("_origin") == "native_image" and not element.get("_image_is_preview")


def image_index(element: Mapping[str, Any]) -> int:
    """The picture's order among the images of the reading (`NativeExtractor`: `image-N`)."""
    return int(str(element["_visual_id"]).removeprefix("image-"))


@dataclass(frozen=True)
class NativeImage:
    """A picture of the local reading and who it is: its digest, format and size. Whether its bytes are at hand is
    `NativeImages.data`'s to say, and whether it is read is the plan's."""
    index: int
    digest: str
    suffix: str
    size: int
    readable: bool  # the OCR can be given it: what `prepare_for_analysis` says of its bytes, not a guess from its name

    def to_json(self) -> dict[str, Any]:
        return {"index": self.index, "digest": self.digest, "suffix": self.suffix, "size": self.size,
                "readable": self.readable}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "NativeImage":
        return cls(data["index"], data["digest"], data["suffix"], data["size"], data["readable"])


@dataclass
class NativeImages:
    """The pictures of a document by who they are, and the bytes of the ones chosen to be read now (by digest; empty
    when only the identification was restored). Three things are kept apart: who a picture is (its digest), whether the
    OCR can be given it (`NativeImage.readable`), and whether it was read (the plan's results)."""
    images: list[NativeImage] = field(default_factory=list)
    data: dict[str, tuple[bytes, str]] = field(default_factory=dict)

    def by_index(self) -> dict[int, NativeImage]:
        return {image.index: image for image in self.images}


def local_images(content: LocalContent) -> list[Mapping[str, Any]]:
    return [element for element in content.elements if is_image(element)]


def _streamed_pictures(path: Path, extractor: NativeExtractor) -> dict[str, dict[str, Any]]:
    """The pictures drawn by the sheets of an XLSX that was read as streams, as the identifying read finds them
    (`parsing.xlsx_pictures`): kept like any other when chosen. Their sheets are not read cell by cell, their
    pictures are read all the same."""
    from indexer.parsing.xlsx_pictures import sheet_pictures
    from indexer.parsing.xlsx_stream import WorkbookStream

    found: dict[str, dict[str, Any]] = {}
    with WorkbookStream(path) as book:
        large = streamed_sheets(book)
    if not large:
        return found
    with zipfile.ZipFile(path) as archive:
        for part in large:
            for picture in sheet_pictures(archive, part.name, part.target):
                if picture.size > MAX_IMAGE_BYTES:
                    found.setdefault(f"sha256:{picture.digest}", {"_asset_id": picture.digest, "_readable": False,
                                                                  "_image_bytes": picture.size,
                                                                  "_image_format": picture.suffix})
                    continue
                data = archive.read(picture.media)
                suffix = sniffed_format(data) or picture.suffix
                readable = prepare_for_analysis(data, suffix) is not None
                found.setdefault(f"sha256:{picture.digest}", {
                    "_asset_id": picture.digest, "_image_bytes": picture.size, "_image_format": suffix,
                    "_readable": readable})
                if readable:
                    extractor.retain(picture.digest, picture.size, data, suffix)
    return found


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


def read_native_images(path: Path, document_format: DocumentFormat, content: LocalContent,
                       wanted: Collection[str] | None = None) -> NativeImages:
    """Identify the pictures of `content` and keep the bytes of the `wanted` ones (every one within the limits when
    None). A picture is paired with the source's by the reference both readings give it (module doc); one the source
    cannot be asked about again is identified by its content where that is known, and has no bytes. A source this
    reading cannot open identifies what its content identifies and nothing else: no picture is guessed."""
    found: dict[str, Mapping[str, Any]] = {}
    extractor = NativeExtractor(None, "native_text", keep_images=True, wanted=None if wanted is None else set(wanted))
    try:
        with _as_read_locally(path, document_format) as readable:
            elements = extractor.extract(readable, document_format.value).elements
        for element in elements:
            if is_image(element) and element.get("_source_ref") and element.get("_asset_id"):
                found.setdefault(element["_source_ref"], element)
    except IndexerError as error:
        LOG.warning("images of a %s source were not read again: %s", document_format.value, error.code)
    except (zipfile.BadZipFile, KeyError, ValueError, IndexError, ElementTree.ParseError) as error:
        LOG.warning("images of a %s source were not read again: %s", document_format.value, type(error).__name__)
    if document_format == DocumentFormat.XLSX:  # what a sheet draws is no matter of how its cells are read
        try:
            found |= {key: value for key, value in _streamed_pictures(path, extractor).items() if key not in found}
        except (zipfile.BadZipFile, KeyError, ValueError, IndexError, ElementTree.ParseError) as error:
            LOG.warning("pictures of streamed sheets were not read again: %s", type(error).__name__)
    paired: list[NativeImage] = []
    for local in local_images(content):
        reference = local.get("_source_ref")
        if not reference:
            continue  # the source says nothing of who this picture is
        again = found.get(reference)
        if reference.startswith("sha256:"):
            digest = reference.removeprefix("sha256:")
            size = (again or local).get("_image_bytes")
            suffix = (again or local).get("_image_format") or ""
        elif again is not None:
            digest, size, suffix = again["_asset_id"], again["_image_bytes"], again["_image_format"]
        else:
            continue
        if size is not None:  # identified; readable only where the source could be asked again and the OCR given it
            paired.append(NativeImage(image_index(local), digest, suffix, size,
                                      bool(again is not None and again.get("_readable"))))
    return NativeImages(paired, dict(extractor.assets))


def distinct(images: Sequence[NativeImage]) -> list[NativeImage]:
    """One picture per digest, in the order they first appear."""
    seen: dict[str, NativeImage] = {}
    for image in images:
        seen.setdefault(image.digest, image)
    return list(seen.values())
