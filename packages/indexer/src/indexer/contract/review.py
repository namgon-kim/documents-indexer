"""Unresolved items and model review of a reading (contract 3.16)."""
from enum import StrEnum
from typing import Any, Literal

from pydantic import AwareDatetime

from indexer.contract.base import ContractModel
from indexer.contract.common import Actor, DocumentId, ElementId, Generation, OverrideId, SourceUnitId
from indexer.contract.values import CharSpan, SourceLocation


class ReviewStage(StrEnum):
    A = "a"  # automatic correction: the item's page image and text
    B = "b"  # quality improvement: the text flow alone


class TextSource(StrEnum):
    FILE = "file"  # the file's own characters
    IMAGE_READING = "image_reading"  # read from a picture by OCR, a vision model or a document parser
    EMBEDDED_OCR = "embedded_ocr"  # invisible text a scanner or OCR program left in the file


class UnresolvedKind(StrEnum):
    TABLE_STRUCTURE = "table_structure"
    HEADING_ROLE = "heading_role"
    UNPLACED_TEXT = "unplaced_text"
    UNLINKED_NOTE = "unlinked_note"
    TRANSCRIPTION = "transcription"
    LINE_BREAK = "line_break"
    PAGE_BOUNDARY = "page_boundary"


STAGE_OF = {UnresolvedKind.LINE_BREAK: ReviewStage.B, UnresolvedKind.PAGE_BOUNDARY: ReviewStage.B}


class ItemState(StrEnum):
    OPEN = "open"  # not asked
    RESOLVED = "resolved"
    UNDETERMINED = "undetermined"  # the model could not tell, or its answer did not pass the check
    FAILED = "failed"  # no usable answer


class RefinementSelection(ContractModel):
    a: bool
    b: bool

    @property
    def any(self) -> bool:
        return self.a or self.b


class UnresolvedItem(ContractModel):
    item_id: str
    document_id: DocumentId
    generation: Generation
    stage: ReviewStage
    kind: UnresolvedKind
    source_unit_id: SourceUnitId
    region_key: str
    input_hash: str
    element_ids: list[ElementId]
    source_location: SourceLocation
    text_source: TextSource
    text: str
    detail: dict[str, Any]
    state: ItemState

    @property
    def element_id(self) -> str:
        return self.element_ids[0]

    @property
    def page_number(self) -> int | None:
        return self.source_location.page_number


class Correction(ContractModel):
    """One change a review made to an element (3.16 원래 글의 보존)."""
    item_id: str  # the unresolved item, or the accepted suggestion
    kind: UnresolvedKind | Literal["typo"]
    before: str
    after: str
    origin: str = "model_generated"  # `user`: the person chose it (3.11)


class StageState(StrEnum):
    NONE = "none"
    NOT_APPLICABLE = "not_applicable"
    NOT_RUN = "not_run"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class RefinementStageState(ContractModel):
    stage: ReviewStage
    state: StageState
    item_counts: dict[ItemState, int]


class TypoState(StrEnum):
    OPEN = "open"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    STALE = "stale"


class TypoSuggestion(ContractModel):
    suggestion_id: str
    document_id: DocumentId
    source_unit_id: SourceUnitId
    element_id: ElementId
    range: CharSpan
    before: str
    after: str
    input_hash: str
    state: TypoState


class OverrideTarget(ContractModel):
    element_id: ElementId
    range: CharSpan
    property: Literal["text"] = "text"


class Override(ContractModel):
    """A person's change to the text (3.11). `input_hash`: of the element's text before any override."""
    override_id: OverrideId
    document_id: DocumentId
    region_key: str
    input_hash: str
    target: OverrideTarget
    operation: Literal["set", "delete", "add"]
    value: str | None = None
    created_by: Actor
    created_at: AwareDatetime
    application_state: Literal["applied", "needs_reconfirmation", "withdrawn"]
