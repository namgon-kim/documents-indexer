"""Plan F-08 `LegacySnapshot` (contract 4.4): pinned legacy index version, fixed access upper bound, current
deletion and security state first, persistence by `snapshot_id`, and index retention."""
import json
from uuid import uuid4

import pytest
from indexer.contract.common import Actor
from indexer.index_publication import IndexPublisher
from indexer.legacy.snapshot import can_read, capture_legacy_snapshot, pinned_manifest, readable_document_ids
from indexer.store.base import MemoryDatabase
from indexer.store.publication.interface import LegacySnapshotRecord
from indexer.store.publication.memory import MemoryLegacySnapshotStore
from indexer.store.registration import register_document

from tests.support.contract_suite import implementations
from tests.support.store_data import USER, meta
from tests.support.stores import memory_stores, postgres_stores
from tests.test_security_service import FakeGateway, context, item, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)
OTHER_USER = Actor(actor_type="user", user_id="u2", role="user")
SPACE = {"embedding_model_id": "embed-a", "embedding_contract": "sha256:" + "e" * 64,
         "query_model": {"model_id": "embed-a", "model_version": 1}, "query_connection_version": 1}


class FakeQdrant:
    def __init__(self):
        self.deleted = []

    def collection_exists(self, name):
        return True

    def delete_collection(self, name):
        self.deleted.append(name)


def write_version(root, *, previous=None, activate=True, manifest=True):
    version = str(uuid4())
    folder = root / version
    folder.mkdir()
    (folder / "build.json").write_text(json.dumps({"version": version, "schema": 1}), encoding="utf-8")
    if manifest:
        data = {"version": version, "collection": "ingestion_" + version.replace("-", ""), "document_ids": [],
                "chunk_count": 0, "created_at": "2026-01-01T00:00:00+00:00", "publication_schema": 1,
                "previous_version": previous, "publication_id": None, "embedding_profile": {}}
        (folder / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
        if activate:
            (root / "active.json").write_text(json.dumps(data), encoding="utf-8")
    return version


def publish(stores, document_id, owner=USER, classification="general"):
    register_document(stores.db, stores.documents, stores.security, meta(document_id, owner=owner))
    service(stores, FakeGateway(classification)).assess(document_id, [item("u1", document_id=document_id)],
                                                         trigger="upload", requested_by=owner)


def snapshot_store(stores):
    if stores.documents.__class__.__name__.startswith("Postgres"):
        from indexer.store.publication.postgres import PostgresLegacySnapshotStore
        return PostgresLegacySnapshotStore(stores.db)
    return MemoryLegacySnapshotStore(stores.db)


@pytest.fixture
def publisher(tmp_path):
    return IndexPublisher(tmp_path, FakeQdrant(), None)


def test_f08_snapshot_pins_version_and_fixes_the_upper_bound(stores, publisher):
    publish(stores, "d1")
    publish(stores, "d2", classification="sensitive")  # User upload → pending
    publish(stores, "d3", owner=OTHER_USER)
    version = write_version(publisher.root)
    snapshots = snapshot_store(stores)
    record = capture_legacy_snapshot(publisher, stores.documents, snapshots, context(USER), [SPACE])
    assert record.index_version == version and record.upper_bound_document_ids == ["d1"]
    assert snapshots.get_legacy_snapshot(record.snapshot_id) == record
    snapshots.save_legacy_snapshot(record)  # idempotent

    publish(stores, "d4")  # newly allowed after capture: never added to the run
    newer = write_version(publisher.root, previous=version)
    assert readable_document_ids(record, stores.documents) == ["d1"]
    assert pinned_manifest(record, publisher)["version"] == version != newer


def test_f08_deletion_and_security_state_override_the_snapshot(stores, publisher):
    publish(stores, "d1")
    publish(stores, "d2")
    record = capture_legacy_snapshot(publisher, stores.documents, snapshot_store(stores), context(USER), [])
    assert record.index_version is None and record.upper_bound_document_ids == ["d1", "d2"]
    # d1 becomes pending through a question-time assessment; d2 is deleted.
    service(stores, FakeGateway("sensitive")).ensure_assessed("d1", [item("u9", "새 내용")], "query", context(USER),
                                                              generation=1, run_id="r1")
    stores.documents.mark_deleted("d2", USER)
    assert readable_document_ids(record, stores.documents) == []
    assert not can_read(record, stores.documents, "d1") and not can_read(record, stores.documents, "d2")


def test_f08_documents_excluded_during_the_run_stay_excluded(stores, publisher):
    publish(stores, "d1")
    record = capture_legacy_snapshot(publisher, stores.documents, snapshot_store(stores), context(USER), [])
    assert can_read(record, stores.documents, "d1")
    assert not can_read(record, stores.documents, "d1", run_excluded=["d1"])
    assert readable_document_ids(record, stores.documents, run_excluded=["d1"]) == []


def test_f08_cleanup_keeps_versions_pinned_by_snapshots(tmp_path):
    qdrant = FakeQdrant()
    publisher = IndexPublisher(tmp_path, qdrant, None)
    pinned = write_version(publisher.root)
    snapshots = MemoryLegacySnapshotStore(MemoryDatabase())
    record = LegacySnapshotRecord.model_validate({
        "snapshot": {"snapshot_id": "s1", "captured_at": "2026-01-01T00:00:00Z", "request_context": context(USER),
                     "embedding_spaces": [], "expires_at": None},
        "index_name": publisher.active_name, "index_version": pinned, "upper_bound_document_ids": []})
    snapshots.save_legacy_snapshot(record)
    write_version(publisher.root, previous=pinned)  # a newer activation records its predecessor
    orphan = write_version(publisher.root, manifest=False)  # an unpublished build
    publisher.cleanup_orphans()
    assert (publisher.root / pinned).is_dir() and not (publisher.root / orphan).exists()
    assert snapshots.referenced_index_versions(publisher.active_name) == {pinned}
    assert pinned_manifest(record, publisher)["version"] == pinned
