"""ObjectStore: interface and file system implementation."""
from indexer.store.objects.filesystem import FileSystemObjectStore
from indexer.store.objects.interface import ObjectStore

__all__ = ["FileSystemObjectStore", "ObjectStore"]
