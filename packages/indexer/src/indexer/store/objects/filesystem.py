"""File system ObjectStore (plan F-03 1-A: large raw tool results). Same atomic write approach as
`artifact_store`: write a temporary file in the target directory, fsync, then publish it. Publishing uses
`os.link`, which fails when the key already exists, so two writers of one key cannot replace each other."""
import hashlib
import os
import tempfile
from pathlib import Path
from typing import BinaryIO

from indexer.store.errors import store_error
from indexer.store.objects.interface import CHUNK_SIZE, check_key


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class FileSystemObjectStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.root.joinpath(*check_key(key).split("/"))

    def put(self, key: str, stream: BinaryIO) -> str:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".writing-")
        temporary = Path(name)
        try:
            digest = hashlib.sha256()
            with os.fdopen(fd, "wb") as target:
                while chunk := stream.read(CHUNK_SIZE):
                    digest.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                if _digest(path) != digest.hexdigest():
                    raise store_error("OBJECT_IMMUTABLE", "the key already holds different content") from None
                return key
            _fsync_directory(path.parent)
            return key
        finally:
            temporary.unlink(missing_ok=True)

    def get(self, key: str) -> BinaryIO:
        try:
            return self._path(key).open("rb")
        except FileNotFoundError:
            raise store_error("RESOURCE_NOT_FOUND", "object does not exist") from None

    def local_path(self, key: str) -> Path:
        """The file holding the object (read only by convention); `RESOURCE_NOT_FOUND` when absent."""
        path = self._path(key)
        if not path.is_file():
            raise store_error("RESOURCE_NOT_FOUND", "object does not exist")
        return path

    def delete(self, key: str) -> None:
        path = self._path(key)
        path.unlink(missing_ok=True)
        for parent in path.parents:  # drop directories the deletion emptied, up to the root
            if parent == self.root or not parent.is_relative_to(self.root):
                break
            try:
                parent.rmdir()
            except OSError:
                break

    def list_keys(self, prefix: str) -> list[str]:
        base = self._path(prefix.rstrip("/"))
        if base.is_file():
            return [prefix.rstrip("/")]
        if not base.is_dir():
            return []
        return sorted(path.relative_to(self.root).as_posix() for path in base.rglob("*")
                      if path.is_file() and not path.name.startswith(".writing-"))
