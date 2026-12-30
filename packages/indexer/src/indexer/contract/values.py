"""Contract 1.2 element references, 1.3 source locations, 1.4 provenance, 1.5 quality and completeness,
1.6 typed values and 1.9 pages. CellRange is defined in 2.5.2 and used by ElementRange."""
from collections.abc import Iterable, Iterator
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import (
    AttemptId,
    CheckId,
    DocumentId,
    ElementId,
    Generation,
    OverrideId,
    RegionId,
    RunId,
    SnapshotId,
    SourceUnitId,
    ToolCallId,
)
from indexer.contract.enums import ReadElementType
from indexer.contract.placeholders import CheckType, ElementType, RouteId, SourceUnitKind

Fraction = Annotated[float, Field(ge=0, le=1)]


# 1.2 element references


class CharSpan(ContractModel):
    start: int
    end: int


class CellRange(ContractModel):
    start_row: int
    start_col: int
    end_row: int
    end_col: int


class RowRange(ContractModel):
    start_row: int
    end_row: int


_RANGE_FIELD = {"cell_range": "cell_range", "row_range": "row_range", "char_span": "char_span",
                "nodes": "node_ids", "fields": "field_ids"}


class ElementRange(ContractModel):
    kind: Literal["cell_range", "row_range", "char_span", "nodes", "fields"]
    cell_range: CellRange | None = None
    row_range: RowRange | None = None
    char_span: CharSpan | None = None
    node_ids: list[ElementId] | None = None
    field_ids: list[ElementId] | None = None

    @model_validator(mode="after")
    def _one_field_for_kind(self):
        filled = {name for name in _RANGE_FIELD.values() if getattr(self, name) is not None}
        if filled != {_RANGE_FIELD[self.kind]}:
            raise ValueError(f"element range of kind {self.kind} must set only {_RANGE_FIELD[self.kind]}")
        return self


class AssessmentSubject(ContractModel):
    """Which logical target an assessment item is (contract 3.13 판별 대상; implementation model ahead of the
    contract text, #61 review R02-1). It is told apart from where the content lies (the item's `SourceRange`) and
    from what the content is (its content hash, which only tells a change of the same target):

    - `unit_label`: the label of a source unit (the unit is the item's range);
    - `content_unit`: content judged together (#51): a section (`element_id`) or a run of consecutive elements,
      with the elements it holds (`element_ids`).
    """
    kind: Literal["unit_label", "content_unit"]
    element_id: ElementId | None = None
    element_ids: list[ElementId] | None = None

    @model_validator(mode="after")
    def _fields_for_kind(self):
        if self.kind == "unit_label" and (self.element_id or self.element_ids):
            raise ValueError("a unit label subject is its range")
        if self.kind == "content_unit" and not self.element_ids:
            raise ValueError("a content unit names the elements it holds")
        return self


class LogicalElementRef(ContractModel):
    document_id: DocumentId
    element_id: ElementId


class ElementRef(ContractModel):
    document_id: DocumentId
    generation: Generation
    element_id: ElementId
    element_type: ReadElementType
    range: ElementRange | None = None


def _element_refs(value: object) -> Iterator[ElementRef]:
    """Every element reference held anywhere in a value of an input model."""
    if isinstance(value, ElementRef):
        yield value
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            yield from _element_refs(getattr(value, name))
    elif isinstance(value, dict):
        for item in value.values():
            yield from _element_refs(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _element_refs(item)


class RequestInput(ContractModel):
    """A request input (contract 0.4): an element reference anywhere in it — however deeply nested — that names an
    unknown `element_type` is refused. The same nested models read as stored records or received responses keep the
    unknown value (`ReadElementType`), so the rule belongs to the input model, not to the reference."""

    @model_validator(mode="after")
    def _known_element_types(self):
        for ref in _element_refs(self):
            if not isinstance(ref.element_type, ElementType):
                raise ValueError(f"unknown element_type: {ref.element_type}")  # noqa: TRY004 - a validation error
        return self


# 1.3 source locations


class BoundingBox(ContractModel):
    x0: Fraction
    y0: Fraction
    x1: Fraction
    y1: Fraction
    rotation: Literal[0, 90, 180, 270] | None = None


class SourceLocation(ContractModel):
    document_id: DocumentId
    source_unit_id: SourceUnitId
    unit_kind: SourceUnitKind
    page_number: int | None = None
    printed_page_label: str | None = None
    bbox: BoundingBox | None = None
    sheet_name: str | None = None
    a1_range: str | None = None
    slide_number: int | None = None
    paragraph_path: list[int] | None = None
    attachment_path: list[str] | None = None
    char_span: CharSpan | None = None


# 1.4 provenance


class ElementPurpose(StrEnum):
    CONTENT = "content"
    NOTICE = "notice"


class Origin(StrEnum):
    SOURCE = "source"
    PARSER = "parser"
    INFERRED = "inferred"
    MODEL_GENERATED = "model_generated"
    USER_VERIFIED = "user_verified"


class Provenance(ContractModel):
    origin: Origin
    route: RouteId | None = None
    attempt_id: AttemptId | None = None
    converted: bool | None = None
    override_id: OverrideId | None = None
    confidence: Fraction | None


# 1.5 quality and completeness


class QualityStatus(StrEnum):
    ACCEPTED = "accepted"
    DEGRADED = "degraded"
    UNPROCESSED = "unprocessed"
    USER_VERIFIED = "user_verified"


def derived_quality(inputs: Iterable[QualityStatus]) -> QualityStatus:
    """The quality of a result computed from `inputs` (1.5): no better than its worst input, so an unprocessed
    input never becomes confirmed by being computed with."""
    found = set(inputs)
    for quality in (QualityStatus.UNPROCESSED, QualityStatus.DEGRADED):
        if quality in found:
            return quality
    return QualityStatus.ACCEPTED


# 1.5: the qualities that establish a result. Extracted content is taken as read correctly (`degraded` carries a
# trust mark, it is not a doubt the judgment acts on); `unprocessed` content was never settled.
ESTABLISHING_QUALITY = frozenset({QualityStatus.ACCEPTED, QualityStatus.DEGRADED, QualityStatus.USER_VERIFIED})


class CoverageGapReason(StrEnum):
    """An unknown reason of a record or response reads as `unknown` (contract 0.4; no request input holds one)."""

    UNPROCESSED = "unprocessed"
    DEFERRED = "deferred"
    FAILED = "failed"
    DEGRADED_PROPERTY = "degraded_property"
    NOT_CLASSIFIED = "not_classified"
    NOT_PUBLISHED = "not_published"
    ATTACHMENT_PENDING = "attachment_pending"
    INDEX_PENDING = "index_pending"
    METHOD_INCOMPLETE = "method_incomplete"
    METHOD_FAILED = "method_failed"
    CAPABILITY_MISSING = "capability_missing"
    LIMIT_EXHAUSTED = "limit_exhausted"
    AMBIGUOUS_SCOPE = "ambiguous_scope"
    UNKNOWN = "unknown"

    @classmethod
    def _missing_(cls, value: object) -> "CoverageGapReason | None":
        return cls.UNKNOWN if isinstance(value, str) else None


class SourceRange(ContractModel):
    document_id: DocumentId
    source_unit_ids: list[SourceUnitId] | None = None
    region_ids: list[RegionId] | None = None
    source_locations: list[SourceLocation] | None = None

    @model_validator(mode="after")
    def _locations_in_document(self):
        if any(location.document_id != self.document_id for location in self.source_locations or ()):
            raise ValueError("source range locations must belong to the same document")
        return self


# SourceRange | ElementRef. ElementRef is tried first: its required fields are a superset of SourceRange's.
CheckedRange = Annotated[ElementRef | SourceRange, Field(union_mode="left_to_right")]


class Completeness(ContractModel):
    state: Literal["complete", "partial", "unknown"]
    reasons: list[CoverageGapReason]
    unconfirmed_ranges: list[CheckedRange] | None = None

    @model_validator(mode="after")
    def _complete_has_no_reasons(self):
        if self.state == "complete" and self.reasons:
            raise ValueError("complete coverage must have no gap reasons")
        return self


# 1.6 typed values


class ValueType(StrEnum):
    TEXT = "text"
    INTEGER = "integer"
    DECIMAL = "decimal"
    PERCENT = "percent"
    CURRENCY = "currency"
    DATE = "date"
    DATETIME = "datetime"
    TIME = "time"
    DURATION = "duration"
    BOOLEAN = "boolean"
    EMPTY = "empty"
    ERROR = "error"
    UNKNOWN = "unknown"


_NUMERIC_VALUE_TYPES = frozenset({"integer", "decimal", "percent", "currency", "duration"})


class UnitSource(ContractModel):
    scope: Literal["cell", "row_header", "column_header", "axis", "caption", "note", "section", "document"]
    element_ref: ElementRef | None = None
    provenance: Provenance


class TypedValue(ContractModel):
    raw: str | None
    value: str | Decimal | bool | None
    value_type: ValueType
    unit: str | None = None
    scale: Annotated[Decimal, Field(gt=0)] | None = None
    unit_state: Literal["confirmed", "unconfirmed", "not_applicable"] | None = None
    unit_source: UnitSource | None = None
    formula: str | None = None
    formula_value_state: Literal["cached", "recalculated", "not_calculated"] | None = None
    display_format: str | None = None
    normalized_text: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _numbers_read_as_decimals(cls, data):
        """A numeric value serialized as a JSON string (decimals are strings, contract 0.3) reads back as a
        decimal, so a stored value equals the value that was written."""
        if (isinstance(data, dict) and isinstance(data.get("value"), str)
                and data.get("value_type") in _NUMERIC_VALUE_TYPES):
            try:
                return {**data, "value": Decimal(data["value"])}
            except ArithmeticError:
                return data
        return data

    def amount(self, unit: str | None = None, scale: Decimal | None = None) -> tuple[Decimal, str | None] | None:
        """The actual amount the value means (1.6): `value × scale` in its unit, a `percent` ratio as % (0.125 is
        12.5 %). `unit`/`scale`: those of the result the value belongs to, used when the value carries none.
        None: not a number."""
        if self.value_type in (ValueType.TEXT, ValueType.BOOLEAN, ValueType.EMPTY) or self.value is None \
                or isinstance(self.value, bool):
            return None
        try:
            number = Decimal(str(self.value).replace(",", ""))
        except ArithmeticError:
            return None
        if self.value_type == ValueType.PERCENT:
            return (number * 100).normalize(), "%"
        return (number * (self.scale or scale or 1)).normalize(), self.unit or unit

    def amount_text(self, unit: str | None = None, scale: Decimal | None = None) -> str:
        """The amount as text (`100000 원`), the same amount code compares (`amount`); a non-number as written."""
        found = self.amount(unit, scale)
        if found is None:
            return str(self.raw if self.raw is not None else "" if self.value is None else self.value)
        number, unit_text = found
        return f"{number:f} {unit_text}".strip() if unit_text else f"{number:f}"


def as_percent(value: TypedValue) -> TypedValue:
    """1.6: a number whose unit is `%` is a percent ratio — `10` under a `%` header is 0.1 of type `percent`,
    shown and compared as 10 %. A value that is already `percent` (a cell with a percent format, `10%` text) is
    kept as it is, so nothing is converted twice. Every place that types a number with the unit `%` (collection,
    query conditions, calculation operands) goes through this one rule."""
    if value.unit != "%" or value.value_type not in (ValueType.INTEGER, ValueType.DECIMAL) or value.value is None \
            or isinstance(value.value, bool):
        return value
    try:
        ratio = Decimal(str(value.value)) * (value.scale or 1) / 100
    except ArithmeticError:
        return value
    return value.model_copy(update={"value": ratio.normalize(), "value_type": ValueType.PERCENT, "scale": None})


# 1.2 evidence references (after the types they embed)


class EvidenceCheckResult(ContractModel):
    check_id: CheckId
    method: CheckType
    conditions: list[str]
    checked_ranges: list[CheckedRange]
    exhaustive: bool
    tool_call_ids: list[ToolCallId]


_EVIDENCE_REQUIRED = {
    "element": ("element_ref",),
    "query_result": ("run_id", "query_plan_hash", "tool_call_id"),
    "calculation": ("run_id", "tool_call_id"),
    "check_result": ("run_id", "check_result"),
}


class EvidenceRef(ContractModel):
    kind: Literal["element", "query_result", "calculation", "check_result"]
    document_ids: list[DocumentId]
    run_id: RunId | None = None
    element_ref: ElementRef | None = None
    query_plan_hash: str | None = None
    tool_call_id: ToolCallId | None = None
    check_result: EvidenceCheckResult | None = None
    inputs: list["EvidenceRef"] | None = None
    snapshot_id: SnapshotId
    source_locations: list[SourceLocation]
    excerpt: str | None = None
    values: list[TypedValue] | None = None
    provenance: Provenance
    quality_status: QualityStatus
    content_hash: str

    @model_validator(mode="after")
    def _fields_for_kind(self):
        missing = [name for name in _EVIDENCE_REQUIRED[self.kind] if getattr(self, name) is None]
        if missing:
            raise ValueError(f"evidence of kind {self.kind} requires {', '.join(missing)}")
        if self.kind == "element" and (len(self.document_ids) != 1 or not self.source_locations):
            raise ValueError("element evidence needs exactly one document and at least one source location")
        return self


# 1.9 lists and pages

class Continuation(ContractModel):
    has_more: bool
    next_cursor: str | None

    @model_validator(mode="after")
    def _last_page_has_no_cursor(self):
        if not self.has_more and self.next_cursor is not None:
            raise ValueError("next_cursor must be null on the last page")
        return self


class Page[T](ContractModel):
    items: list[T]
    continuation: Continuation
    total_count: int | None
