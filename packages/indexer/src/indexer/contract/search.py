"""Contract 5.1 search representations and embedding records, 5.2 channel executions, 5.3 search requests and
5.4 search responses. `RepresentationKind`, `SearchChannel` and `SearchChannelState` live with the capability
types (3.10) that report them."""
from datetime import date
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, model_validator

from indexer.contract.base import ContractModel
from indexer.contract.capabilities import RepresentationKind, SearchChannel
from indexer.contract.common import (
    CollectionId,
    DocumentId,
    ElementId,
    ModelId,
    PublicationId,
    RepresentationId,
    RequestContext,
    SnapshotId,
)
from indexer.contract.documents import Validity
from indexer.contract.enums import ElementType
from indexer.contract.errors import Error
from indexer.contract.values import (
    CharSpan,
    CheckedRange,
    Completeness,
    ElementRange,
    ElementRef,
    Page,
    Provenance,
    QualityStatus,
    SourceLocation,
    SourceRange,
)

# 5.1


class Representation(ContractModel):
    representation_id: RepresentationId
    kind: RepresentationKind
    document_id: DocumentId
    element_ids: Annotated[list[ElementId], Field(min_length=1)]
    text: str
    representation_version: str
    element_type: ElementType
    section_element_id: ElementId | None
    page_numbers: list[int] | None = None
    excluded_from_fact_search: bool
    content_hash: str


class RepresentationMembership(ContractModel):
    publication_id: PublicationId
    representation_id: RepresentationId
    element_refs: Annotated[list[ElementRef], Field(min_length=1)]
    quality_status: QualityStatus
    validity: Validity
    effective_date: date | None
    semantic_type: str | None
    # the main language of the document, told with the overview this membership holds (#58); None for every other
    # representation and when the overview call did not tell it
    language: str | None = None


class EmbeddingRecord(ContractModel):
    representation_id: RepresentationId
    embedding_model_id: ModelId
    embedding_contract: str
    embedding_input_hash: str
    dimension_count: Annotated[int, Field(ge=1)]


# 5.2


class ChannelExecution(ContractModel):
    channel: SearchChannel
    embedding_contract: str | None = None
    outcome: Literal["ok", "empty", "partial", "error", "not_applicable"]
    target_ranges: list[CheckedRange]
    completed_ranges: list[CheckedRange]
    error: Error | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.channel == SearchChannel.DENSE and not self.embedding_contract:
            raise ValueError("a dense execution names its embedding space")
        if self.outcome == "error" and self.error is None:
            raise ValueError("an error outcome carries its error")
        return self


# 5.3


class Normalization(StrEnum):
    UNICODE_NFC = "unicode_nfc"
    CASE_FOLD = "case_fold"
    WIDTH_FOLD = "width_fold"
    WHITESPACE_COLLAPSE = "whitespace_collapse"
    PUNCTUATION_STRIP = "punctuation_strip"


class ExactMatchCondition(ContractModel):
    target: Literal["identifier", "name", "text"]
    values: Annotated[list[Annotated[str, Field(min_length=1, max_length=2000)]], Field(min_length=1, max_length=50)]
    expansion_values: list[str] | None = None
    normalization: list[Normalization]
    match: Literal["token", "substring", "exact"]

    @model_validator(mode="after")
    def _exact_target(self):
        if self.match == "exact" and self.target == "text":
            raise ValueError("exact matching applies to identifiers and names (5.3)")
        return self


class PageNumberRange(ContractModel):
    start: Annotated[int, Field(ge=1)]
    end: Annotated[int, Field(ge=1)]


class SearchFilter(ContractModel):
    document_ids: list[DocumentId] | None = None
    collection_ids: list[CollectionId] | None = None
    tags_any: list[str] | None = None
    tags_all: list[str] | None = None
    section_refs: list[ElementRef] | None = None
    element_types: list[ElementType] | None = None
    page_range: PageNumberRange | None = None
    effective_on: date | None = None
    include_validity: list[Validity] | None = None
    quality_statuses: list[QualityStatus] | None = None


MAX_RANKED_LIMIT = 20


class SearchRequest(ContractModel):
    snapshot_id: SnapshotId
    request_context: RequestContext
    mode: Literal["ranked", "exact_match"]
    query: Annotated[str, Field(min_length=1, max_length=2000)] | None = None
    exact_conditions: Annotated[list[ExactMatchCondition], Field(min_length=1)] | None = None
    filter: SearchFilter | None = None
    representation_kinds: list[RepresentationKind] | None = None
    channels: list[SearchChannel] | None = None
    embedding_model_ids: list[ModelId] | None = None
    rerank: bool | None = None
    limit: Annotated[int, Field(ge=1)]
    cursor: str | None = None
    result_unit: Literal["document", "element", "occurrence"] | None = None

    @model_validator(mode="after")
    def _mode_fields(self):
        if self.mode == "ranked":
            if self.query is None or not self.query.strip():
                raise ValueError("a ranked search needs a query")
            if self.limit > MAX_RANKED_LIMIT:
                raise ValueError(f"a ranked search returns at most {MAX_RANKED_LIMIT} results")
            if self.cursor is not None or self.result_unit is not None:
                raise ValueError("cursor and result_unit belong to exact_match")
        elif not self.exact_conditions:
            raise ValueError("an exact_match search needs exact_conditions")
        return self


# 5.4


class Occurrence(ContractModel):
    """`SearchHit.occurrences` item: where a match occurs inside the element."""
    char_span: CharSpan | None = None
    source_location: SourceLocation
    element_range: ElementRange | None = None


class SearchHit(ContractModel):
    element_ref: ElementRef
    representation_id: RepresentationId | None = None
    representation_kind: RepresentationKind | None = None
    rank: Annotated[int, Field(ge=1)] | None = None
    score: float | None
    matched_channels: list[SearchChannel]
    excerpt: str
    generated: bool
    source_locations: list[SourceLocation]
    provenance: Provenance
    quality_status: QualityStatus
    occurrences: list[Occurrence] | None = None
    occurrence_count: Annotated[int, Field(ge=0)] | None = None


class SearchCounts(ContractModel):
    retrieved_count: Annotated[int, Field(ge=0)]
    reranked_count: Annotated[int, Field(ge=0)] | None
    returned_count: Annotated[int, Field(ge=0)]


class ExactMatchCoverage(ContractModel):
    conditions: list[ExactMatchCondition]
    scanned_document_count: Annotated[int, Field(ge=0)]
    matched_document_count: Annotated[int, Field(ge=0)]
    matched_element_count: Annotated[int, Field(ge=0)]
    occurrence_count: Annotated[int, Field(ge=0)] | None
    scope_completeness: Completeness
    exhausted: bool


class SearchResponse(ContractModel):
    mode: Literal["ranked", "exact_match"]
    hits: Page[SearchHit]
    channels_used: list[ChannelExecution]
    counts: SearchCounts
    exact_coverage: ExactMatchCoverage | None = None
    # Implementation field (not in contract 5.5): the reranking model's failure; the search results are kept
    # in their search order with `reranked_count = null`.
    rerank_error: Error | None = None
    # Implementation fields (#61 review R06-1): the documents whose candidates were left out because their
    # pre-provision check before reranking did not complete, and that check's error (`SECURITY_CHECK_INCOMPLETE`,
    # retryable as the checks were). Such a result is not a verified absence: the tool reports it as `partial`.
    unchecked_ranges: list[SourceRange] | None = None
    check_error: Error | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.mode == "exact_match" and self.exact_coverage is None:
            raise ValueError("an exact_match response carries its coverage")
        if self.mode == "ranked" and (self.hits.continuation.has_more or self.hits.total_count is not None):
            raise ValueError("ranked results have no continuation and no total count (5.4)")
        return self
