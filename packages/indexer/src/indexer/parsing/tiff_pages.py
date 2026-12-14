"""The pages of a TIFF file as page images (issue #56).

A TIFF holds any number of pages (frames); each is one source unit (`page`), sent to the layout analysis as an image
like a PNG or JPEG document is. The source file is never changed: a page is rendered to a PNG for the request only.

- The count of pages is read from the file's directory of images, without decoding any of them.
- A page is decoded alone, one at a time, so a large file is never held whole. A page over `MAX_PAGE_PIXELS`, or one
  Pillow cannot decode (a compression or color model it has no codec for), is `TiffPageError`: that page is
  unread, the other pages are not affected.
- Compression: what Pillow decodes — uncompressed, LZW, PackBits, Deflate (Adobe), JPEG and, with libtiff, CCITT
  Group 3/4 (the usual scanner formats). Others fail per page, with the reason.
- Transparency is flattened to white and 16-bit or palette pages are converted to 8-bit, as for other images
  (`parsing.native_documents.image_for_analysis`).
"""
import io
from pathlib import Path

from PIL import Image, UnidentifiedImageError

MAX_PAGE_PIXELS = 40_000_000  # as `parsing.native_documents.image_for_analysis`


class TiffError(ValueError):
    """The file is not a readable TIFF (the message never carries content)."""


class TiffPageError(TiffError):
    """One page cannot be rendered."""


def page_count(path: Path) -> int:
    try:
        with Image.open(path) as image:
            if image.format != "TIFF":
                raise TiffError("TIFF 파일이 아닙니다.")
            return int(getattr(image, "n_frames", 1))
    except Image.DecompressionBombError as error:  # a page far over `MAX_PAGE_PIXELS`: not a damaged file
        raise TiffError("쪽 이미지가 처리 한도(화소 수)를 크게 넘습니다. 해상도를 낮춰 다시 올려 주세요.") from error
    except (UnidentifiedImageError, OSError, SyntaxError) as error:
        raise TiffError("TIFF 파일을 열 수 없습니다.") from error


def page_png(path: Path, page: int) -> bytes:
    """Page `page` (from 1) as PNG bytes."""
    try:
        with Image.open(path) as image:
            if not 1 <= page <= int(getattr(image, "n_frames", 1)):
                raise TiffPageError("없는 쪽입니다.")
            image.seek(page - 1)
            if image.width * image.height > MAX_PAGE_PIXELS:
                raise TiffPageError("쪽 이미지가 너무 큽니다.")
            return _png(image)
    except TiffError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError, TypeError,
            Image.DecompressionBombError, NotImplementedError) as error:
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
