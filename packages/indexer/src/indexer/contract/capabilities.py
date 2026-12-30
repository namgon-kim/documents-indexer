"""Contract 3.10 capability information, with the 5.1 `RepresentationKind` and 5.2 `SearchChannel`·
`SearchChannelState` it reports. An unknown `CapabilityState` of a record or response reads as `unsupported`
(contract 0.4; no request input holds one)."""
from datetime import date
from enum import StrEnum

from pydantic import model_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import DocumentId, Generation, ModelId
from indexer.contract.documents import Validity
from indexer.contract.enums import ReadElementType, RelationLayer, TableTrait
from indexer.contract.ingestion import ProcessingPhase
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import ElementRef, QualityStatus


class RepresentationKind(StrEnum):
    BLOCK_CHUNK = "block_chunk"
    SECTION_SUMMARY = "section_summary"
    TABLE_SUMMARY = "table_summary"
    TABLE_ROW = "table_row"
    FORM = "form"
    DIAGRAM = "diagram"
    DOCUMENT_OVERVIEW = "document_overview"
    DATASET_SCHEMA = "dataset_schema"


class SearchChannel(StrEnum):
    LEXICAL = "lexical"
    DENSE = "dense"
    EXACT_MATCH = "exact_match"


class CapabilityState(StrEnum):
    AVAILABLE = "available"
    LIMITED = "limited"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"

    @classmethod
    def _missing_(cls, value: object) -> "CapabilityState | None":
        return cls.UNSUPPORTED if isinstance(value, str) else None


class Operation(StrEnum):
    EXACT_LOOKUP = "exact_lookup"
    FILTER = "filter"
    SORT = "sort"
    AGGREGATE = "aggregate"
    ENUMERATE = "enumerate"
    COMPARE = "compare"
    RELATION_TRAVERSAL = "relation_traversal"
    RANGE_SCAN = "range_scan"


class SearchChannelState(ContractModel):
    channel: SearchChannel
    embedding_model_id: ModelId | None = None
    embedding_contract: str | None = None
    state: CapabilityState
    reason: str | None = None


class OperationState(ContractModel):
    """`{ state: CapabilityState, limitations: string[] }`; `limited` states its limitations (3.10)."""
    state: CapabilityState
    limitations: list[str]

    @model_validator(mode="after")
    def _limited_has_limitations(self):
        if self.state == CapabilityState.LIMITED and not self.limitations:
            raise ValueError("a limited operation must state its limitations")
        return self


class CapabilityRevision(ContractModel):
    validity: Validity
    effective_date: date | None
    revises_document_id: DocumentId | None = None


class SourceUnitCount(ContractModel):
    unit_kind: SourceUnitKind
    count: int


class ChildDocumentPhase(ContractModel):
    document_id: DocumentId
    phase: ProcessingPhase


class DocumentCapabilities(ContractModel):
    generation: Generation
    phase: ProcessingPhase
    search_channels: list[SearchChannelState]
    representation_kinds: list[RepresentationKind]
    exact_match_supported: bool
    element_counts: dict[ReadElementType, dict[QualityStatus, int]]
    table_trait_counts: dict[TableTrait, int]
    operations: dict[Operation, OperationState]
    relation_layers: list[RelationLayer]
    revision: CapabilityRevision
    source_units: list[SourceUnitCount]
    child_documents: list[ChildDocumentPhase]


class ElementCapabilities(ContractModel):
    element_ref: ElementRef
    operations: dict[Operation, OperationState]
