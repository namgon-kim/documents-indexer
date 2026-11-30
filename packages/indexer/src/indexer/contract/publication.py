"""Contract 4.1 document generation state, 4.3 lineage between generations and 4.4 read snapshots."""
from datetime import datetime
from typing import Literal

from pydantic import model_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import (
    DocumentId,
    ElementId,
    Generation,
    ModelId,
    PublicationId,
    RequestContext,
    SnapshotId,
)
from indexer.contract.model_refs import ModelRef
from indexer.contract.values import ElementRef

# 4.1


class DocumentGenerationState(ContractModel):
    document_id: DocumentId
    active_generation: Generation | None
    active_publication_id: PublicationId | None
    latest_generation: Generation | None
    deleted_at: datetime | None

    @model_validator(mode="after")
    def _active_was_issued(self):
        if self.active_generation is not None and (
                self.latest_generation is None or self.active_generation > self.latest_generation):
            raise ValueError("the active generation must have been issued")
        if (self.active_generation is None) != (self.active_publication_id is None):
            raise ValueError("active_generation and active_publication_id go together")
        return self


# 4.3

_LINEAGE_SHAPE = {  # kind -> (from count rule, to count rule)
    "same": (lambda n: n == 1, lambda n: n == 1),
    "split": (lambda n: n == 1, lambda n: n >= 2),
    "merged": (lambda n: n >= 2, lambda n: n == 1),
    "removed": (lambda n: n >= 1, lambda n: n == 0),
    "added": (lambda n: n == 0, lambda n: n >= 1),
}


class LineageMapping(ContractModel):
    kind: Literal["same", "split", "merged", "removed", "added"]
    from_element_ids: list[ElementId]
    to_element_ids: list[ElementId]

    @model_validator(mode="after")
    def _shape(self):
        from_rule, to_rule = _LINEAGE_SHAPE[self.kind]
        if not from_rule(len(self.from_element_ids)) or not to_rule(len(self.to_element_ids)):
            raise ValueError(f"{self.kind} mapping has the wrong number of elements (4.3)")
        return self


class ElementLineage(ContractModel):
    document_id: DocumentId
    from_generation: Generation
    to_generation: Generation
    mappings: list[LineageMapping]

    @model_validator(mode="after")
    def _check(self):
        if self.from_generation >= self.to_generation:
            raise ValueError("lineage goes from an earlier generation to a later one")
        seen_from = [element_id for mapping in self.mappings for element_id in mapping.from_element_ids]
        seen_to = [element_id for mapping in self.mappings for element_id in mapping.to_element_ids]
        if len(set(seen_from)) != len(seen_from) or len(set(seen_to)) != len(seen_to):
            raise ValueError("each element appears in at most one lineage mapping per side")
        return self


class LatestResolution(ContractModel):
    state: Literal["same", "split", "merged", "removed"]
    element_refs: list[ElementRef]


# 4.4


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
