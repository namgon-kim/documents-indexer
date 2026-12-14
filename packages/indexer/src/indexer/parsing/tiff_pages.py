"""The pages of a TIFF file as page images (issue #56).

A TIFF holds any number of pages (frames); each is one source unit (`page`), sent to the layout analysis as an image
like a PNG or JPEG document is. The source file is never changed: a page is rendered to a PNG for the request only.

Listing the pages and decoding one are separate, because one page that cannot be decoded must not take the others
with it:
- `page_count` reads the file's own directory of images — the chain of image file directories (IFDs) — and nothing
  else: no pixel and no compression is looked at. Pillow's frame count (`n_frames`) sets up every frame, so a single
  frame with a compression Pillow cannot decode makes it fail for the whole file; the chain is walked here. Page
  `n` is the `n`-th directory, as Pillow's `seek(n - 1)` counts frames. Classic TIFF and BigTIFF are read;
- `page_png` decodes one page, alone: it seeks to it without counting the frames after it. A page over
  `MAX_PAGE_PIXELS`, or one Pillow cannot decode, is `TiffPageError`: that page is unread, the others are not
  affected. (Pillow sets up the first directory when it opens a file, so a first page that cannot be decoded makes
  every page report it.)

Compression: what Pillow decodes — uncompressed, LZW, PackBits, Deflate (Adobe), JPEG and, with libtiff, CCITT Group
3/4 (the usual scanner formats). Transparency is flattened to white and 16-bit or palette pages are converted to
8-bit, as for other images (`parsing.native_documents.image_for_analysis`).
"""
import io
import struct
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


def page_count(path: Path) -> int:
    """The number of image directories of the file, from the chain itself (module doc)."""
    try:
        with path.open("rb") as stream:
            order, big, offset = _header(stream)
            size = path.stat().st_size
            count_format, entry, next_format, count_bytes = ("Q", 20, "Q", 8) if big else ("H", 12, "I", 2)
            seen: set[int] = set()
            pages = 0
            while offset:
                if offset in seen or offset >= size or pages >= MAX_PAGES:
                    raise TiffError("TIFF 파일의 쪽 목록이 손상되었습니다.")
                seen.add(offset)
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
                pages += 1
    except (OSError, struct.error) as error:
        raise TiffError("TIFF 파일을 열 수 없습니다.") from error
    if pages == 0:
        raise TiffError("TIFF 파일에 쪽이 없습니다.")
    return pages


def page_png(path: Path, page: int) -> bytes:
    """Page `page` (from 1) as PNG bytes."""
    try:
        with Image.open(path) as image:
            if image.format != "TIFF":
                raise TiffError("TIFF 파일이 아닙니다.")
            image.seek(page - 1)  # this page's directory only: the frames after it are not set up
            if image.width * image.height > MAX_PAGE_PIXELS:
                raise TiffPageError("쪽 이미지가 너무 큽니다.")
            return _png(image)
    except TiffError:
        raise
    except Image.DecompressionBombError as error:
        raise TiffPageError("쪽 이미지가 처리 한도(화소 수)를 크게 넘습니다.") from error
    except Exception as error:
        raise TiffPageError("이 쪽의 이미지를 읽을 수 없습니다(지원하지 않는 압축 또는 색 형식이거나 손상).") from error


def _png(frame: Image.Image) -> bytes:
    if frame.mode in ("I", "I;16", "I;16L", "I;16B", "F"):
        frame = frame.point(lambda value: value * (1 / 256)).convert("L")
    rgba = frame.convert("RGBA")
    background = Image.new("RGB", rgba.size, "white")
    background.paste(rgba, mask=rgba.getchannel("A"))
    output = io.BytesIO()
    background.save(output, format="PNG")
    return output.getvalue()
