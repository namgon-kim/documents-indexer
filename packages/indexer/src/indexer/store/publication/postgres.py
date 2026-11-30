"""PostgreSQL LegacySnapshotStore (schema `publication`)."""
from indexer.contract.common import SnapshotId
from indexer.store.base import same_or_conflict
from indexer.store.db import Database, jsonb
from indexer.store.publication.interface import LegacySnapshotRecord


class PostgresLegacySnapshotStore:
    def __init__(self, db: Database):
        self._db = db

    def save_legacy_snapshot(self, record: LegacySnapshotRecord) -> None:
        snapshot = record.snapshot
        with self._db.transaction() as conn:
            inserted = self._db.run(conn, """INSERT INTO {publication}.legacy_snapshots (snapshot_id, index_name,
                index_version, record, captured_at, expires_at) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (snapshot_id) DO NOTHING""",
                                    (snapshot.snapshot_id, record.index_name, record.index_version,
                                     jsonb(record.model_dump(mode="json")), snapshot.captured_at, snapshot.expires_at))
            if not inserted:
                same_or_conflict(self._get(conn, snapshot.snapshot_id), record, "legacy snapshot")

    def _get(self, conn, snapshot_id: str) -> LegacySnapshotRecord | None:
        row = self._db.one(conn, "SELECT record FROM {publication}.legacy_snapshots WHERE snapshot_id = %s",
                           (snapshot_id,))
        return LegacySnapshotRecord.model_validate(row["record"]) if row else None

    def get_legacy_snapshot(self, snapshot_id: SnapshotId) -> LegacySnapshotRecord | None:
        with self._db.transaction() as conn:
            return self._get(conn, snapshot_id)

    def referenced_index_versions(self, index_name: str) -> set[str]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT DISTINCT index_version FROM {publication}.legacy_snapshots
                WHERE index_name = %s AND index_version IS NOT NULL""", (index_name,))
            return {row["index_version"] for row in rows}
