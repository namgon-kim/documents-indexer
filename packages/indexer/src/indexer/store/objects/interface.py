"""ObjectStore (contract 4.5, 4.7).

Keys are immutable: writing different content to an existing key is `OBJECT_IMMUTABLE`, writing the same
content again is a no-op. Content moves as streams in chunks. Key layout is the caller's decision; keys that
start with the document (`documents/<document_id>/...`) can be found and removed per document (4.7).
Deletion is idempotent; the retention, reference and cancellation rules of 4.6 are the caller's check.
"""
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Protocol

from indexer.store.errors import store_error

CHUNK_SIZE = 1024 * 1024
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")


def check_key(key: str) -> str:
    segments = key.split("/")
    if not key or len(key) > 1024 or not all(_SEGMENT.fullmatch(segment) for segment in segments):
        raise store_error("INVALID_REQUEST", "object key must be relative path segments of [A-Za-z0-9._-]")
    return key


class ObjectStore(Protocol):
    def put(self, key: str, stream: BinaryIO) -> str: ...
    def get(self, key: str) -> BinaryIO:
        """An open binary stream; the caller closes it. `RESOURCE_NOT_FOUND` when the key is absent."""
    def delete(self, key: str) -> None: ...
    def list_keys(self, prefix: str) -> list[str]:
        """Keys under `prefix` (a key prefix ending at a segment boundary, e.g. `documents/<id>`), sorted;
        used to find and remove one document's objects (4.7)."""


@contextmanager
def local_file(store: ObjectStore, key: str) -> Iterator[Path]:
    """A local path holding the object while the block runs (design table-datasets §10.6): the store's own file
    when it keeps one (`local_path`), otherwise a temporary copy removed afterwards."""
    own = getattr(store, "local_path", None)
    if own is not None:
        yield own(key)
        return
    with store.get(key) as source, tempfile.NamedTemporaryFile(prefix="object-", delete=True) as target:
        shutil.copyfileobj(source, target, CHUNK_SIZE)
        target.flush()
        yield Path(target.name)
