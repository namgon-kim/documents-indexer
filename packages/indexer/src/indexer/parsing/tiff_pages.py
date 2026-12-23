"""The pages of a TIFF file as page images (issue #56).

A TIFF holds any number of pages; each is one source unit (`page`), sent to the layout analysis as an image like a
PNG or JPEG document is. The source file is never changed: a page is rendered to a PNG for the request only.

Listing the pages and decoding one are separate, and each page is decoded on its own, so one page that cannot be
decoded never takes the others with it:
- `page_count` reads the file's own chain of image file directories (IFDs) — one per page — and nothing else: no
  pixel, no compression. Pillow's frame count (`n_frames`) sets up every frame, so one frame Pillow cannot decode
  fails it for the whole file. Classic TIFF and BigTIFF are read;
- `page_png` opens the file for Pillow through a read-only view whose only difference is the file header's pointer
  to the first directory, which points at the wanted page's. Pillow then opens that page as its first and only one:
  no other directory is looked at, not even the real first page's. A page over `MAX_PAGE_PIXELS`, or one Pillow
  cannot decode, is `TiffPageError`: that page is unread, the others are not affected.

Compression: what Pillow decodes — uncompressed, LZW, PackBits, Deflate (Adobe), JPEG and, with libtiff, CCITT Group
3/4 (the usual scanner formats). Transparency is flattened to white and 16-bit or palette pages are converted to
8-bit, as for other images (`parsing.native_documents.image_for_analysis`).
"""
import io
import struct
from functools import lru_cache
from pathlib import Path

from PIL import Image

MAX_PAGE_PIXELS = 40_000_000  # as `parsing.native_documents.image_for_analysis`
MAX_PAGES = 100_000  # directories followed: a chain longer than this is a loop or a broken file


class TiffError(ValueError):
    """The file is not a readable TIFF (the message never carries content)."""


class TiffPageError(TiffError):
    """One page cannot be rendered."""


def _header(stream) -> tuple[str, bool, int]:
    """(byte order, BigTIFF, offset of the first directory)."""
    head = stream.read(16)
    order = {b"II": "<", b"MM": ">"}.get(head[:2])
    if order is None or len(head) < 8:
        raise TiffError("TIFF 파일이 아닙니다.")
    version = struct.unpack(order + "H", head[2:4])[0]
    if version == 42:
        return order, False, struct.unpack(order + "I", head[4:8])[0]
    if version == 43 and len(head) >= 16 and struct.unpack(order + "H", head[4:6])[0] == 8:
        return order, True, struct.unpack(order + "Q", head[8:16])[0]
    raise TiffError("TIFF 파일이 아닙니다.")


def _directories(path: Path) -> tuple[str, bool, tuple[int, ...]]:
    """(byte order, BigTIFF, the offset of each page's directory) from the directory chain itself."""
    try:
        with path.open("rb") as stream:
            order, big, offset = _header(stream)
            size = path.stat().st_size
            count_format, entry, next_format, count_bytes = ("Q", 20, "Q", 8) if big else ("H", 12, "I", 2)
            seen: set[int] = set()
            offsets: list[int] = []
            while offset:
                if offset in seen or offset >= size or len(offsets) >= MAX_PAGES:
                    raise TiffError("TIFF 파일의 쪽 목록이 손상되었습니다.")
                seen.add(offset)
                offsets.append(offset)
                stream.seek(offset)
                raw = stream.read(count_bytes)
                if len(raw) < count_bytes:
                    raise TiffError("TIFF 파일의 쪽 목록이 손상되었습니다.")
                entries = struct.unpack(order + count_format, raw)[0]
                stream.seek(offset + count_bytes + entries * entry)
                following = stream.read(8 if big else 4)
                if len(following) < (8 if big else 4):
                    raise TiffError("TIFF 파일의 쪽 목록이 손상되었습니다.")
                offset = struct.unpack(order + next_format, following)[0]
    except (OSError, struct.error) as error:
        raise TiffError("TIFF 파일을 열 수 없습니다.") from error
    if not offsets:
        raise TiffError("TIFF 파일에 쪽이 없습니다.")
    return order, big, tuple(offsets)


@lru_cache(maxsize=8)
def _chain(path: str, size: int, modified: int) -> tuple[str, bool, tuple[int, ...]]:
    return _directories(Path(path))


def _pages(path: Path):
    status = path.stat()
    return _chain(str(path), status.st_size, status.st_mtime_ns)


def page_count(path: Path) -> int:
    """The number of image directories of the file, from the chain itself (module doc)."""
    return len(_pages(path)[2])


class _FirstDirectoryAt(io.RawIOBase):
    """Read-only view of a TIFF file in which the header's pointer to the first directory is `offset`: Pillow opens
    that directory as the file's first image. Every other byte is the file's own; the file is not changed."""

    def __init__(self, path: Path, at: int, pointer: bytes):
        super().__init__()
        self._file = path.open("rb", buffering=0)
        self._at, self._pointer = at, pointer

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._file.seek(offset, whence)

    def tell(self) -> int:
        return self._file.tell()

    def fileno(self) -> int:  # libtiff reads pages by directory offset from the real file: no copy in memory
        return self._file.fileno()

    def readinto(self, buffer) -> int:
        start = self._file.tell()
        count = self._file.readinto(buffer) or 0
        for index in range(max(start, self._at), min(start + count, self._at + len(self._pointer))):
            buffer[index - start] = self._pointer[index - self._at]
        return count

    def close(self) -> None:
        self._file.close()
        super().close()


def page_png(path: Path, page: int) -> bytes:
    """Page `page` (from 1) as PNG bytes."""
    order, big, offsets = _pages(path)
    if not 1 <= page <= len(offsets):
        raise TiffPageError("없는 쪽입니다.")
    pointer = struct.pack(order + ("Q" if big else "I"), offsets[page - 1])
    try:
        with _FirstDirectoryAt(path, 8 if big else 4, pointer) as view, Image.open(view) as image:
            if image.format != "TIFF":
                raise TiffError("TIFF 파일이 아닙니다.")
            if image.width * image.height > MAX_PAGE_PIXELS:
                raise TiffPageError("쪽 이미지가 너무 큽니다.")
            return png_on_white(image)
    except TiffError:
        raise
    except Image.DecompressionBombError as error:
        raise TiffPageError("쪽 이미지가 처리 한도(화소 수)를 크게 넘습니다.") from error
    except Exception as error:
        raise TiffPageError("이 쪽의 이미지를 읽을 수 없습니다(지원하지 않는 압축 또는 색 형식이거나 손상).") from error


def png_on_white(frame: Image.Image) -> bytes:
    """The picture as an 8-bit PNG: 16-bit and float samples scaled, what shows through drawn as paper."""
    if frame.mode in ("I", "I;16", "I;16L", "I;16B", "F"):
        frame = frame.point(lambda value: value * (1 / 256)).convert("L")
    rgba = frame.convert("RGBA")
    background = Image.new("RGB", rgba.size, "white")
    background.paste(rgba, mask=rgba.getchannel("A"))
    output = io.BytesIO()
    background.save(output, format="PNG")
    return output.getvalue()
