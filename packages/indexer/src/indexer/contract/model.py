"""Contract 2 document model: 2.2 model version, 2.5 common skeleton and type extensions, 2.5.8 datasets,
2.8 entities and mentions, 2.9 relations and 2.10 document overview. 2.3 enumerations are in `enums`.

`ElementExtension.data` stays a JSON object here: only the element's type bundle (`indexer.element_types`)
reads and writes it (2.5), validating it with the extension type of `EXTENSION_TYPES`. A stored element with an
unknown `element_type` is read with its common skeleton only (contract 0.4, 2.2): the extension is dropped.
"""
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from indexer.contract.base import ContractModel
from indexer.contract.capabilities import DocumentCapabilities
from indexer.contract.common import (
    DatasetId,
    DocumentId,
    ElementId,
    EntityId,
    Generation,
    RegionId,
    RelationId,
    SourceUnitId,
)
from indexer.contract.enums import (
    ElementType,
    FigureClass,
    RelationLayer,
    RelationType,
    TableKind,
    TableTrait,
    TextRole,
    table_complexity,
)
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import (
    AssessmentSubject,
    BoundingBox,
    CellRange,
    ElementPurpose,
    ElementRef,
    Provenance,
    QualityStatus,
    RowRange,
    SourceLocation,
    TypedValue,
)
from indexer.contract.values import Origin as _Origin

NonNegative = Annotated[int, Field(ge=0)]
Positive = Annotated[int, Field(ge=1)]
PositiveDecimal = Annotated[Decimal, Field(gt=0)]

# 2.2 model version


class ModelVersion(ContractModel):
    core: str
    extensions: dict[ElementType, str]


# 2.5 common skeleton


class TextStyle(ContractModel):
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    strikethrough: bool | None = None
    font_size_pt: float | None = None
    color: Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")] | None = None
    fill: Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")] | None = None


class ElementExtension(ContractModel):
    type: ElementType
    version: str
    data: dict[str, Any]


def _known_element_type(value: Any) -> bool:
    return isinstance(value, ElementType) or value in ElementType._value2member_map_


class Element(ContractModel):
    element_id: ElementId
    document_id: DocumentId
    generation: Generation
    # A known value is an `ElementType`; an unknown stored value stays a string (common skeleton only).
    element_type: Annotated[ElementType | str, Field(union_mode="left_to_right")]
    text_role: TextRole | None = None
    parent_element_id: ElementId | None
    order: NonNegative
    text: str
    style: TextStyle | None = None
    source_locations: Annotated[list[SourceLocation], Field(min_length=1)]
    region_ids: list[RegionId]
    provenance: Provenance
    quality_status: QualityStatus
    purpose: ElementPurpose = ElementPurpose.CONTENT  # `notice`: the system's words, shown, never evidence
    extension: ElementExtension | None = None

    @model_validator(mode="before")
    @classmethod
    def _unknown_type_reads_skeleton(cls, data: Any) -> Any:
        if isinstance(data, dict) and not _known_element_type(data.get("element_type")) and "extension" in data:
            data = {key: value for key, value in data.items() if key != "extension"}
        return data

    @model_validator(mode="after")
    def _check(self):
        if self.element_type == ElementType.TEXT and self.text_role is None:
            raise ValueError("text elements require text_role")
        if self.extension is not None and self.extension.type != self.element_type:
            raise ValueError("extension type must equal element_type")
        if any(location.document_id != self.document_id for location in self.source_locations):
            raise ValueError("element source locations must belong to the element's document")
        return self

    @property
    def known_type(self) -> bool:
        return isinstance(self.element_type, ElementType)


# 2.5.1 section


class PageRange(ContractModel):
    start: Positive
    end: Positive


class SectionExtension(ContractModel):
    level: Positive
    number_label: str | None = None
    title: str
    page_range: PageRange | None = None


# 2.5.2 table


class TableFragment(ContractModel):
    source_unit_id: SourceUnitId
    row_range: RowRange
    bbox: BoundingBox | None = None
    link_provenance: Provenance | None = None


class TableCheckItem(ContractModel):
    """One pre-provision check item of a dataset table's content (contract 3.13 판별 여부, implementation field
    ahead of the contract text): a `table_value` item of a row part of the table's cells or the `body_text` item of
    its caption, by the location of the element part it came from, its evidence kind and its content hash. A
    dataset table keeps only some of its cells, so its check items are recorded when its dataset is built
    (`security.elements`)."""
    source_location: SourceLocation
    evidence_kind: EvidenceKind
    content_hash: str
    # the table's element and the rows of the block, or the element (its caption). None: recorded before the
    # subjects (table extension < 1.2.0): such a table is reprocessed (`security.elements.needs_reprocess`)
    subject: AssessmentSubject | None = None


class SourceCell(ContractModel):
    row: Positive
    col: Positive


class Cell(ContractModel):
    row: NonNegative
    col: NonNegative
    source_cell: SourceCell | None = None
    row_span: Positive
    col_span: Positive
    value: TypedValue
    style: TextStyle | None = None
    note: str | None = None
    is_header: bool
    provenance: Provenance
    quality_status: QualityStatus


class AxisNode(ContractModel):
    axis_node_id: str
    orientation: Literal["row", "column"]
    level: NonNegative
    label: str
    parent_axis_node_id: str | None
    header_cells: CellRange | None = None
    span: CellRange
    unit: str | None = None
    scale: PositiveDecimal | None = None
    reference_date: date | None = None
    is_total: bool
    provenance: Provenance


class SumCheck(ContractModel):
    total_cell: CellRange
    component_cells: list[CellRange]
    stated: Decimal | None
    computed: Decimal | None
    result: Literal["match", "mismatch", "not_computable"]


class TableExtension(ContractModel):
    table_kind: TableKind
    traits: list[TableTrait]
    table_complexity: Annotated[int, Field(ge=0, le=4)]
    row_count: NonNegative
    column_count: NonNegative
    caption_element_id: ElementId | None = None
    fragments: Annotated[list[TableFragment], Field(min_length=1)]
    cells: list[Cell]
    axes: list[AxisNode]
    sum_checks: list[SumCheck]
    representation: Literal["grid", "dataset"]
    hidden_rows: list[NonNegative] | None = None
    uncertain_total_rows: list[NonNegative] | None = None
    dataset_id: DatasetId | None = None
    # how the dataset's structure was read (design table-datasets §4): `source`, `inferred` or `unresolved`
    dataset_structure: Literal["source", "inferred", "unresolved"] | None = None
    # the check items of a dataset table's whole content (all its rows, every part of a table merged across
    # pages), since the element keeps only some of its cells: written with every dataset table (table extension
    # 1.1.0). A dataset table without them was published before (#61 review R10): it reads as before, is not
    # provided (`security.elements.needs_reprocess`) and is replaced when its document is reprocessed.
    check_items: list[TableCheckItem] | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.table_complexity != table_complexity(self.traits):
            raise ValueError("table_complexity is the highest grade among the traits")
        if self.representation == "dataset" and self.dataset_id is None:
            raise ValueError("dataset representation requires dataset_id")
        if self.check_items is not None and self.representation != "dataset":
            raise ValueError("check_items belong to a dataset table")
        if any(cell.row + cell.row_span > self.row_count or cell.col + cell.col_span > self.column_count
               for cell in self.cells):
            raise ValueError("cells must lie inside the grid")
        return self


# 2.5.3 figure


class GeneratedText(ContractModel):
    """`{ text: string, provenance: Provenance }` of `FigureExtension.description` and `DocumentOverview.summary`."""
    text: str
    provenance: Provenance


class FigureExtension(ContractModel):
    figure_class: FigureClass
    image_object_key: str
    caption_element_id: ElementId | None = None
    description: GeneratedText | None = None
    ocr_text: str | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.figure_class not in {FigureClass.DECORATIVE, FigureClass.PHOTO, FigureClass.TEXT_DENSE}:
            raise ValueError("chart and diagram regions are chart and diagram elements, not figures")
        if self.description is not None and self.description.provenance.origin != _Origin.MODEL_GENERATED:
            raise ValueError("figure descriptions are model_generated")
        return self


# 2.5.4 chart


class ChartPoint(ContractModel):
    category: str
    value: TypedValue


class ChartSeries(ContractModel):
    name: str
    unit: str | None = None
    points: list[ChartPoint]


class ChartExtension(ContractModel):
    chart_type: str
    title: str | None = None
    category_axis_label: str | None = None
    value_axis_label: str | None = None
    series: list[ChartSeries]
    source_range: SourceLocation | None = None


# 2.5.5 diagram


class LegendEntry(ContractModel):
    key: str
    meaning: str


class DiagramNode(ContractModel):
    node_id: ElementId
    label: str
    bbox: BoundingBox | None = None
    group_id: str | None = None
    entity_id: EntityId | None = None
    provenance: Provenance


class DiagramEdge(ContractModel):
    edge_id: ElementId
    source_node_id: ElementId
    target_node_id: ElementId
    directed: bool
    label: str | None = None
    edge_kind: str | None = None
    sequence: int | None = None
    extraction_agreement: Literal["agreed", "disagreed", "single_pass", "not_applicable"]
    provenance: Provenance


class DiagramGroup(ContractModel):
    group_id: str
    label: str | None = None
    parent_group_id: str | None = None
    member_node_ids: list[ElementId]


class DiagramExtension(ContractModel):
    diagram_kind: Literal["hierarchy", "flow", "composition", "membership"]
    legend: list[LegendEntry]
    nodes: list[DiagramNode]
    edges: list[DiagramEdge]
    groups: list[DiagramGroup]

    @model_validator(mode="after")
    def _check(self):
        if self.diagram_kind == "membership" and self.edges:
            raise ValueError("membership diagrams have no edges")
        nodes = {node.node_id for node in self.nodes}
        if any(edge.source_node_id not in nodes or edge.target_node_id not in nodes for edge in self.edges):
            raise ValueError("diagram edges must connect diagram nodes")
        return self


# 2.5.6 form


class FormField(ContractModel):
    field_id: ElementId
    label: str
    field_kind: Literal["text_input", "checkbox", "radio", "date", "signature", "other"]
    value: TypedValue | None = None
    check_state: Literal["checked", "unchecked", "unknown"] | None = None
    provenance: Provenance


class FormExtension(ContractModel):
    form_state: Literal["blank", "filled", "unknown"]
    fields: list[FormField]


# 2.5.7 formula


class FormulaExtension(ContractModel):
    latex: str | None = None
    plain_text: str | None = None
    source_format: Literal["omml", "hwp_equation", "mathml", "image", "other"]


# 2.5.8 dataset


class DatasetExtension(ContractModel):
    dataset_id: DatasetId


# Extension data type of each element type (2.5). `text` has no extension.
EXTENSION_TYPES: dict[ElementType, type[ContractModel]] = {
    ElementType.SECTION: SectionExtension,
    ElementType.TABLE: TableExtension,
    ElementType.FIGURE: FigureExtension,
    ElementType.CHART: ChartExtension,
    ElementType.DIAGRAM: DiagramExtension,
    ElementType.FORM: FormExtension,
    ElementType.FORMULA: FormulaExtension,
    ElementType.DATASET: DatasetExtension,
}


# 2.8 entities and mentions


class EntityIdentifier(ContractModel):
    scheme: str
    value: str


class Entity(ContractModel):
    entity_id: EntityId
    entity_kind: str
    canonical_name: str
    identifiers: list[EntityIdentifier]
    aliases: list[str]
    merged_into: EntityId | None = None
    merged_at: datetime | None = None

    @model_validator(mode="after")
    def _merge_pair(self):
        if (self.merged_into is None) != (self.merged_at is None):
            raise ValueError("merged_into and merged_at go together")
        return self


class Mention(ContractModel):
    entity_id: EntityId | None
    element_ref: ElementRef
    surface_text: str
    resolution: Literal["exact", "alias", "anaphora", "unresolved"]
    candidate_entity_ids: list[EntityId] | None = None
    provenance: Provenance


# 2.9 relations


class RelationEndpoint(ContractModel):
    element_ref: ElementRef | None = None
    entity_id: EntityId | None = None
    document_id: DocumentId | None = None

    @model_validator(mode="after")
    def _exactly_one(self):
        if sum(value is not None for value in (self.element_ref, self.entity_id, self.document_id)) != 1:
            raise ValueError("a relation endpoint sets exactly one of element_ref, entity_id, document_id")
        return self


class Relation(ContractModel):
    relation_id: RelationId
    document_id: DocumentId
    generation: Generation
    relation_type: RelationType
    layer: RelationLayer
    source: RelationEndpoint
    target: RelationEndpoint
    provenance: Provenance
    evidence_locations: list[SourceLocation]
    usable_as_evidence: bool

    @model_validator(mode="after")
    def _check(self):
        semantic = self.relation_type == RelationType.SEMANTIC
        if semantic != isinstance(self, SemanticRelation):
            raise ValueError("semantic relations are SemanticRelation (with semantic_label)")
        if (semantic or self.layer == RelationLayer.SEMANTIC) and self.usable_as_evidence:
            raise ValueError("semantic relations are never usable as evidence")
        if self.relation_type == RelationType.DIAGRAM_EDGE:
            raise ValueError("diagram_edge is a derived view of DiagramEdge and is not stored (2.9)")
        return self


class SemanticRelation(Relation):
    """2.9: a `semantic` relation carries `semantic_label` (the fixed relation kind of the document type)."""
    semantic_label: str


def read_relation(record: dict[str, Any]) -> Relation:
    """Stored-record reading: an unknown relation type is a `semantic` relation that is never evidence (0.4)."""
    relation_type = record.get("relation_type")
    if relation_type not in RelationType._value2member_map_:
        record = {**record, "relation_type": RelationType.SEMANTIC.value, "layer": RelationLayer.SEMANTIC.value,
                  "usable_as_evidence": False, "semantic_label": record.get("semantic_label") or str(relation_type)}
    if record.get("relation_type") == RelationType.SEMANTIC.value:
        return SemanticRelation.model_validate(record)
    return Relation.model_validate(record)


# 2.10 document overview


class DocumentOverview(ContractModel):
    document_id: DocumentId
    generation: Generation
    title: str | None
    issuer: str | None
    semantic_type: str | None
    document_date: date | None
    outline: list[ElementId]
    summary: GeneratedText | None
    capabilities: DocumentCapabilities

    @model_validator(mode="after")
    def _same_generation(self):
        if self.capabilities.generation != self.generation:
            raise ValueError("overview capabilities must describe the same generation")
        return self
