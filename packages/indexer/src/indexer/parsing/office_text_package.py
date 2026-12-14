"""A structural view of an Office package without retaining embedded image bytes."""

import hashlib
import io
import shutil
import struct
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from PIL import Image
from PIL.PngImagePlugin import PngInfo

from indexer.contracts import IndexerError
from indexer.office_inspection import MAX_ENTRIES, MAX_EXPANDED_BYTES


def _placeholder(digest, size):
    """A tiny valid raster that says which payload it stands for: the digest and size of the payload it replaced."""
    meta = PngInfo()
    meta.add_text('source-sha256', digest)
    meta.add_text('source-bytes', str(size))
    buffer = io.BytesIO()
    Image.new('RGB', (1, 1)).save(buffer, format='PNG', pnginfo=meta)
    return buffer.getvalue()


def placeholder_identity(data):
    """(digest, size) of the payload a placeholder replaced, or (None, None) for anything else. The placeholder is
    read as the bytes it is (its text chunks), never decoded as a picture."""
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(b'\x89PNG\r\n\x1a\n'):
        return None, None
    fields, position = {}, 8
    while position + 8 <= len(data):
        length, kind = struct.unpack('>I4s', data[position:position + 8])
        body = data[position + 8:position + 8 + length]
        if kind == b'tEXt' and b'\x00' in body:
            key, _, value = body.partition(b'\x00')
            fields[key.decode('latin-1')] = value.decode('latin-1')
        position += 12 + length
        if kind == b'IEND':
            break
    try:
        return fields['source-sha256'], int(fields['source-bytes'])
    except (KeyError, ValueError):
        return None, None


def _image_parts(archive):
    types = ET.fromstring(archive.read('[Content_Types].xml'))
    defaults = {node.get('Extension', '').lower(): node.get('ContentType', '')
                for node in types if node.tag.endswith('}Default')}
    overrides = {node.get('PartName', '').lstrip('/'): node.get('ContentType', '')
                 for node in types if node.tag.endswith('}Override')}
    return {info.filename for info in archive.infolist()
            if overrides.get(info.filename, defaults.get(Path(info.filename).suffix.lstrip('.').lower(), ''))
            .lower().startswith('image/')}


@contextmanager
def office_text_package(path):
    """Keep relationships and drawing anchors while substituting disposable image data.

    Office readers eagerly load media even when only structure is requested. The
    temporary package is never published; image payloads are streamed solely to
    verify archive integrity, and are replaced by a tiny valid raster for readers
    that insist on opening them. The source package itself remains unchanged.
    """
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / Path(path).name
        with ZipFile(path) as source, ZipFile(target, 'w') as result:
            entries = source.infolist()
            names = [info.filename for info in entries]
            if len(entries) > MAX_ENTRIES or sum(info.file_size for info in entries) > MAX_EXPANDED_BYTES:
                raise IndexerError('ARCHIVE_LIMIT', '압축 해제 크기 또는 파일 개수 제한을 초과했습니다.', 413)
            if len(names) != len(set(names)) or any(
                info.flag_bits & 1 or '\\' in info.filename or PurePosixPath(info.filename).is_absolute()
                or '..' in PurePosixPath(info.filename).parts for info in entries
            ):
                raise ValueError('invalid Office package structure')
            images = _image_parts(source)
            for info in entries:
                with source.open(info) as incoming:
                    if info.filename in images:
                        digest, size = hashlib.sha256(), 0
                        while chunk := incoming.read(1024 * 1024):
                            digest.update(chunk)
                            size += len(chunk)
                        result.writestr(info, _placeholder(digest.hexdigest(), size))
                    else:
                        with result.open(info, 'w') as outgoing:
                            shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
        yield target
