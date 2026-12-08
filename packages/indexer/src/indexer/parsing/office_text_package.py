"""A structural view of an Office package without retaining embedded image bytes."""

import io
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from PIL import Image

from indexer.contracts import IndexerError
from indexer.office_inspection import MAX_ENTRIES, MAX_EXPANDED_BYTES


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
        placeholder = io.BytesIO()
        Image.new('RGB', (1, 1)).save(placeholder, format='PNG')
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
                        while incoming.read(1024 * 1024):
                            pass
                        result.writestr(info, placeholder.getvalue())
                    else:
                        with result.open(info, 'w') as outgoing:
                            shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
        yield target
