"""In-memory LegacySnapshotStore."""
from indexer.contract.common import SnapshotId
from indexer.store.base import MemoryDatabase, same_or_conflict
from indexer.store.publication.interface import LegacySnapshotRecord

SNAPSHOTS = "publication.legacy_snapshots"


class MemoryLegacySnapshotStore:
    def __init__(self, db: MemoryDatabase):
        self._db = db

    def save_legacy_snapshot(self, record: LegacySnapshotRecord) -> None:
        with self._db.transaction():
            rows = self._db.table(SNAPSHOTS)
            if not same_or_conflict(rows.get(record.snapshot_id), record, "legacy snapshot"):
                rows[record.snapshot_id] = record

    def get_legacy_snapshot(self, snapshot_id: SnapshotId) -> LegacySnapshotRecord | None:
        with self._db.transaction():
            return self._db.table(SNAPSHOTS).get(snapshot_id)

    def referenced_index_versions(self, index_name: str) -> set[str]:
        with self._db.transaction():
            return {record.index_version for record in self._db.table(SNAPSHOTS).values()
                    if record.index_name == index_name and record.index_version is not None}
