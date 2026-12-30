"""Contract 3.2 `SourceUnit`, 3.4 `EvidenceCoverage`, 3.5 `Region` and 3.7 `Candidate`.

The enumerations they use are in `enums` (3.3–3.6) and `source_units` (3.2 `SourceUnitKind`, 3.4 `EvidenceKind`).
"""
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from indexer.contract.base import ContractModel
from indexer.contract.capabilities import SearchChannel
from indexer.contract.common import AttemptId, DocumentId, Generation, RegionId, ReviewItemId, SourceUnitId
from indexer.contract.enums import (
    ContentType,
    DocumentCategory,
    FigureClass,
    ReadElementType,
    RegionStatus,
    SourceLayer,
    TableKind,
    TableTrait,
)
from indexer.contract.source_units import EvidenceKind, SourceUnitKind
from indexer.contract.values import (
    BoundingBox,
    Completeness,
    CoverageGapReason,
    QualityStatus,
    SourceRange,
)

# 3.4 EvidenceCoverage


class IndexedCoverage(ContractModel):
    """One `EvidenceCoverage.indexed` item: index coverage of one channel (`dense`: one per embedding space)."""
    channel: SearchChannel
    embedding_contract: str | None = None
    completeness: Completeness

    @model_validator(mode="after")
    def _dense_has_space(self):
        if self.channel == SearchChannel.DENSE and not self.embedding_contract:
            raise ValueError("dense index coverage names its embedding_contract")
        return self


class EvidenceCoverage(ContractModel):
    generation: Generation | None
    region_id: RegionId | None = None
    source_range: SourceRange | None = None
    evidence_kind: EvidenceKind
    may_contain: Literal["yes", "no", "unknown"]
    extracted: Completeness
    validated: Completeness
    unverified_properties: list[str]
    indexed: list[IndexedCoverage]

    @model_validator(mode="after")
    def _unpublished_is_unknown(self):
        if self.generation is None:
            for completeness in (self.extracted, self.validated, *(item.completeness for item in self.indexed)):
                if completeness.state != "unknown" or CoverageGapReason.NOT_PUBLISHED not in completeness.reasons:
                    raise ValueError("coverage before the basic publication is unknown (not_published)")
        return self


# 3.2 SourceUnit


class SourceUnit(ContractModel):
    source_unit_id: SourceUnitId
    document_id: DocumentId
    unit_kind: SourceUnitKind
    ordinal: Annotated[int, Field(ge=1)]
    label: str | None = None
    source_layer: SourceLayer
    category: DocumentCategory | None = None
    classification_state: Literal["classified", "skipped_by_category", "not_classified"]
    child_document_id: DocumentId | None = None
    evidence_coverage: list[EvidenceCoverage]


# 3.5 Region

TextComplexity = Annotated[int, Field(ge=0, le=3)]

# 3.5: the element quality a region status gives (None: no element, or the previous generation's value).
REGION_QUALITY: dict[RegionStatus, QualityStatus | None] = {
    RegionStatus.DETECTED: None,
    RegionStatus.CLASSIFIED: None,
    RegionStatus.PROCESSING: None,
    RegionStatus.ACCEPTED: QualityStatus.ACCEPTED,
    RegionStatus.DEGRADED: QualityStatus.DEGRADED,
    RegionStatus.FAILED: QualityStatus.UNPROCESSED,
    RegionStatus.DEFERRED: QualityStatus.UNPROCESSED,
    RegionStatus.USER_VERIFIED: QualityStatus.USER_VERIFIED,
    RegionStatus.EXCLUDED: None,
}


class Region(ContractModel):
    region_id: RegionId
    document_id: DocumentId
    source_unit_id: SourceUnitId
    region_key: str
    bbox: BoundingBox | None = None
    source_layer: SourceLayer
    content_type: ContentType
    content_subtype: str | None = None
    table_kind: TableKind | None = None
    table_traits: list[TableTrait] | None = None
    text_complexity: TextComplexity | None = None
    figure_class: FigureClass | None = None
    classification_confidence: Annotated[float, Field(ge=0, le=1)] | None
    status: RegionStatus
    verified_properties: list[str]
    unverified_properties: list[str]
    evidence_kinds: list[EvidenceKind]
    input_hash: str
    attempt_ids: list[AttemptId]
    review_item_id: ReviewItemId | None = None

    @model_validator(mode="after")
    def _fields_for_content_type(self):
        table = self.content_type == ContentType.TABLE
        if not table and (self.table_kind is not None or self.table_traits is not None):
            raise ValueError("table_kind and table_traits are for table regions")
        if self.content_type != ContentType.TEXT and self.text_complexity is not None:
            raise ValueError("text_complexity is for text regions")
        if self.content_type != ContentType.FIGURE and self.figure_class is not None:
            raise ValueError("figure_class is for figure regions")
        return self


# 3.7 Candidate


class CandidateSchema(ContractModel):
    name: str
    version: str


class Candidate(ContractModel):
    candidate_id: str
    region_id: RegionId
    attempt_id: AttemptId
    element_type: ReadElementType
    schema_: CandidateSchema = Field(alias="schema")
    data: dict[str, Any]
    source_text: str | None = None

    # `schema` is the contract field name; the attribute is `schema_` because `BaseModel` owns `schema`.
    model_config = ContractModel.model_config | {"validate_by_name": True, "validate_by_alias": True,
                                                 "serialize_by_alias": True}
