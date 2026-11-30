"""Contract 4.4 read snapshots."""
from datetime import datetime

from indexer.contract.base import ContractModel
from indexer.contract.common import ModelId, RequestContext, SnapshotId
from indexer.contract.model_refs import ModelRef


class EmbeddingSpace(ContractModel):
    embedding_model_id: ModelId
    embedding_contract: str
    query_model: ModelRef
    query_connection_version: int


class ReadSnapshot(ContractModel):
    snapshot_id: SnapshotId
    captured_at: datetime
    request_context: RequestContext
    embedding_spaces: list[EmbeddingSpace]
    expires_at: datetime | None
