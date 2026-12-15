"""The pictures a worksheet draws, read from the package parts alone (issue #55).

A worksheet read as a stream (`xlsx_stream`: too large for the cell reader) still draws pictures, and what a picture
holds is not decided by how the cells of its sheet are read. The sheet's drawing part names each picture and the cell
it is anchored at; the picture's payload is a media part of the package. Nothing here opens the sheet's own XML (its
size is why it is streamed): the relationship parts and the drawing part are small.
"""
import hashlib
import posixpath
from dataclasses import dataclass
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl.utils import get_column_letter

from indexer.office_inspection import _read_part

_DRAWING = "/drawing"
_EMBED = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"


@dataclass(frozen=True)
class SheetPicture:
    sheet: str
    cell: str | None  # the cell the picture is anchored at
    media: str  # the package part that holds its payload
    digest: str  # SHA-256 of the payload, the picture's identity
    size: int
    suffix: str


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _targets(archive: ZipFile, rels: str, base: str, kind: str | None = None) -> dict[str, str]:
    """relationship id → package path, of the relationships whose type ends in `kind` (any when None)."""
    if rels not in archive.namelist():
        return {}
    found = {}
    for node in ElementTree.fromstring(_read_part(archive, rels)):
        if node.get("TargetMode") == "External" or (kind and not node.get("Type", "").endswith(kind)):
            continue
        target = node.get("Target", "")
        path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(base, target))
        if not path.startswith(("../", "/")) and "\\" not in path:
            found[node.get("Id")] = path
    return found


def digest_of(archive: ZipFile, name: str) -> tuple[str, int]:
    """SHA-256 and size of a part, streamed."""
    digest, size = hashlib.sha256(), 0
    with archive.open(name) as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def sheet_pictures(archive: ZipFile, sheet: str, target: str) -> list[SheetPicture]:
    """The pictures the worksheet part `target` draws, in drawing order."""
    folder, name = posixpath.split(target)
    pictures = []
    for drawing in _targets(archive, posixpath.join(folder, "_rels", f"{name}.rels"), folder, _DRAWING).values():
        if drawing not in archive.namelist():
            continue
        drawing_folder, drawing_name = posixpath.split(drawing)
        media = _targets(archive, posixpath.join(drawing_folder, "_rels", f"{drawing_name}.rels"), drawing_folder)
        for anchor in ElementTree.fromstring(_read_part(archive, drawing)):
            origin = next((node for node in anchor if _local(node.tag) == "from"), None)
            cell = None
            if origin is not None:
                position = {_local(node.tag): node.text for node in origin}
                try:
                    cell = f"{get_column_letter(int(position['col']) + 1)}{int(position['row']) + 1}"
                except (KeyError, TypeError, ValueError):
                    cell = None
            for blip in (node for node in anchor.iter() if _local(node.tag) == "blip"):
                part = media.get(blip.get(_EMBED))
                if part is None or part not in archive.namelist():
                    continue
                digest, size = digest_of(archive, part)
                pictures.append(SheetPicture(sheet, cell, part, digest, size, posixpath.splitext(part)[1].lstrip(".")))
    return pictures
