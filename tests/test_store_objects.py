"""Contract 4.5 / 4.7 ObjectStore (file system implementation, plan F-03 1-A)."""
import io
import os
import threading

import pytest
from indexer.store.errors import StoreError
from indexer.store.objects import FileSystemObjectStore
from indexer.store.objects import interface as objects


def test_4_7_put_get_delete_streams(tmp_path, monkeypatch):
    monkeypatch.setattr(objects, "CHUNK_SIZE", 4)
    store = FileSystemObjectStore(tmp_path)
    assert store.put("documents/d1/raw/r1.json", io.BytesIO(b"0123456789")) == "documents/d1/raw/r1.json"
    with store.get("documents/d1/raw/r1.json") as stream:
        assert stream.read() == b"0123456789"
    store.delete("documents/d1/raw/r1.json")
    store.delete("documents/d1/raw/r1.json")  # idempotent
    with pytest.raises(StoreError) as caught:
        store.get("documents/d1/raw/r1.json")
    assert caught.value.code == "RESOURCE_NOT_FOUND"
    assert not [path for path in tmp_path.rglob(".writing-*")]


def test_4_7_keys_are_immutable(tmp_path):
    store = FileSystemObjectStore(tmp_path)
    store.put("k", io.BytesIO(b"same"))
    store.put("k", io.BytesIO(b"same"))  # identical retry
    with pytest.raises(StoreError) as caught:
        store.put("k", io.BytesIO(b"different"))
    assert caught.value.code == "OBJECT_IMMUTABLE"
    with store.get("k") as stream:
        assert stream.read() == b"same"


def test_4_7_concurrent_writers_of_one_key_keep_one_content(tmp_path, monkeypatch):
    store = FileSystemObjectStore(tmp_path)
    barrier, results = threading.Barrier(4, timeout=30), []
    link = os.link

    def link_together(source, target):
        barrier.wait()  # every writer has written its content and none has published yet
        link(source, target)

    monkeypatch.setattr(os, "link", link_together)

    def write(content):
        try:
            store.put("k", io.BytesIO(content))
            results.append(content)
        except StoreError as error:
            results.append(error.code)

    threads = [threading.Thread(target=write, args=(bytes([65 + index]) * 1000,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with store.get("k") as stream:
        kept = stream.read()
    assert results.count(kept) == 1 and results.count("OBJECT_IMMUTABLE") == 3


@pytest.mark.parametrize("key", ["", "/abs", "a/../b", "a//b", ".hidden", "a/b c"])
def test_4_7_rejects_unsafe_keys(tmp_path, key):
    with pytest.raises(StoreError):
        FileSystemObjectStore(tmp_path).put(key, io.BytesIO(b"x"))
