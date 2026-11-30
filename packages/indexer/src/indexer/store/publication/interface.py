"""Legacy read snapshots (plan F-08 `LegacySnapshot`, contract 4.4).

Why here: contract 4.5 places `capture_snapshot` in `PublicationStore`, and the snapshot record must outlive
the process (runs and citations refer to `snapshot_id`; plan F-08 스냅샷 이전 needs the fixed index version
and target set later). Stores do not judge access (contract 4.5, 11.2), so the access upper bound is computed
by the caller with `indexer.access` (`indexer.legacy.snapshot.capture_legacy_snapshot`) and only stored here.

A record pins the active legacy index version (`IndexPublisher` manifest of `index_name`) and the documents
accessible at capture time. Deletion and security state are not part of the record: they are judged again on
every read (contract 4.4 우선 규칙).
"""
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from indexer.contract.common import DocumentId, SnapshotId
from indexer.contract.publication import ReadSnapshot


class LegacySnapshotRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot: ReadSnapshot
    index_name: str
    index_version: str | None
    upper_bound_document_ids: list[DocumentId]

    @property
    def snapshot_id(self) -> SnapshotId:
        return self.snapshot.snapshot_id


class LegacySnapshotStore(Protocol):
    def save_legacy_snapshot(self, record: LegacySnapshotRecord) -> None:
        """Idempotent for the same record; a different record under the same id is rejected."""

    def get_legacy_snapshot(self, snapshot_id: SnapshotId) -> LegacySnapshotRecord | None: ...

    def referenced_index_versions(self, index_name: str) -> set[str]:
        """Index versions pinned by stored snapshots of `index_name` (retention checks of the legacy index)."""
