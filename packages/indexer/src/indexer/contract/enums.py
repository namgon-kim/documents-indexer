"""Contract enumerations referenced across contract modules (leaf module: imports nothing from `indexer`).

2.3 `ElementType`·`TextRole`, 2.9 `RelationType`·`RelationLayer`, 3.3 `DocumentCategory`, 3.4 `SourceLayer`·
`ContentType`·`TableKind`·`TableTrait`·`FigureClass`, 3.5 `RegionStatus` (with its transitions), 3.6 `RouteId`, 7.4 `CheckType`.
They replace the string stand-ins of `placeholders`, which re-exports the ones older modules import from there.

Read fallbacks (contract 0.4): a stored element with an unknown `ElementType` is read with its common skeleton
only and a stored relation with an unknown `RelationType` is read as `semantic` (`model`). Request inputs with
unknown values and every other enumeration here reject values outside the contract.
"""
from enum import StrEnum
from typing import Annotated

from pydantic import Field


class ElementType(StrEnum):
    SECTION = "section"
    TEXT = "text"
    TABLE = "table"
    FIGURE = "figure"
    CHART = "chart"
    DIAGRAM = "diagram"
    FORM = "form"
    FORMULA = "formula"
    DATASET = "dataset"


# The `element_type` of a stored record or a received response (contract 0.4): an unknown value stays a string, and
# only the common skeleton of what it names is interpreted. Request inputs refuse it (`values.RequestInput`).
ReadElementType = Annotated[ElementType | str, Field(union_mode="left_to_right")]


class ParagraphBounds(StrEnum):
    """Whether the reading that made a text element gave where the source paragraph starts and ends (2.5)."""
    STATED = "stated"
    UNSTATED = "unstated"


class TextRole(StrEnum):
    BODY = "body"
    LIST_ITEM = "list_item"
    CAPTION = "caption"
    FOOTNOTE = "footnote"
    ENDNOTE = "endnote"
    HEADER = "header"
    FOOTER = "footer"
    PAGE_NUMBER = "page_number"
    TABLE_OF_CONTENTS = "table_of_contents"
    CODE = "code"
    MARKING = "marking"
    TRACKED_CHANGE = "tracked_change"
    COMMENT = "comment"
    OTHER = "other"


class DocumentCategory(StrEnum):
    TEXT_CENTRIC = "text_centric"
    TABLE_CENTRIC = "table_centric"
    VISUAL_CENTRIC = "visual_centric"
    SCANNED = "scanned"
    FORM = "form"
    DATA = "data"
    MARKUP_OR_MAIL = "markup_or_mail"


class SourceLayer(StrEnum):
    NATIVE_STRUCTURE = "native_structure"
    TEXT_LAYER = "text_layer"
    BROKEN_TEXT_LAYER = "broken_text_layer"
    IMAGE = "image"
    EMBEDDED_OBJECT = "embedded_object"
    CONVERTED = "converted"
    MARKUP = "markup"
    CONTAINER = "container"


class ContentType(StrEnum):
    TEXT = "text"
    TABLE = "table"
    FIGURE = "figure"
    FORMULA = "formula"
    FORM = "form"
    MARKING = "marking"
    EMBEDDED_OBJECT = "embedded_object"
    DATASET = "dataset"


class TableKind(StrEnum):
    DATA = "data"
    KEY_VALUE = "key_value"
    TRANSPOSED = "transposed"
    CROSS_TAB = "cross_tab"
    COMPARISON = "comparison"
    LAYOUT = "layout"


class TableTrait(StrEnum):
    MERGED_CELLS = "merged_cells"
    MULTI_LEVEL_HEADER = "multi_level_header"
    COMPLEX_MERGE = "complex_merge"
    ROW_HIERARCHY = "row_hierarchy"
    MULTI_VALUE_CELL = "multi_value_cell"
    BORDERLESS = "borderless"
    PAGE_SPLIT = "page_split"
    SIDE_BY_SIDE = "side_by_side"
    NESTED = "nested"
    ROTATED = "rotated"
    LARGE = "large"


# 3.4 trait grades; `TableExtension.table_complexity` is the highest grade among the traits (0 without traits).
TABLE_TRAIT_GRADE: dict[TableTrait, int] = {
    TableTrait.MERGED_CELLS: 1, TableTrait.MULTI_LEVEL_HEADER: 1,
    TableTrait.COMPLEX_MERGE: 2, TableTrait.ROW_HIERARCHY: 2, TableTrait.MULTI_VALUE_CELL: 2,
    TableTrait.BORDERLESS: 2,
    TableTrait.PAGE_SPLIT: 3, TableTrait.SIDE_BY_SIDE: 3, TableTrait.NESTED: 3, TableTrait.ROTATED: 3,
    TableTrait.LARGE: 4,
}


def table_complexity(traits) -> int:
    return max((TABLE_TRAIT_GRADE[TableTrait(trait)] for trait in traits), default=0)


class FigureClass(StrEnum):
    DECORATIVE = "decorative"  # F0
    PHOTO = "photo"  # F1
    CHART = "chart"  # F2
    DIAGRAM = "diagram"  # F3
    TEXT_DENSE = "text_dense"  # F4


class RegionStatus(StrEnum):
    DETECTED = "detected"
    CLASSIFIED = "classified"
    PROCESSING = "processing"
    ACCEPTED = "accepted"
    DEGRADED = "degraded"
    FAILED = "failed"
    DEFERRED = "deferred"
    USER_VERIFIED = "user_verified"
    EXCLUDED = "excluded"


# 3.5: the only allowed transitions ("위에 없는 전이는 허용하지 않는다").
REGION_TRANSITIONS: dict[RegionStatus, frozenset[RegionStatus]] = {
    RegionStatus.DETECTED: frozenset({RegionStatus.CLASSIFIED}),
    RegionStatus.CLASSIFIED: frozenset({RegionStatus.PROCESSING, RegionStatus.DEFERRED, RegionStatus.EXCLUDED}),
    RegionStatus.PROCESSING: frozenset({RegionStatus.ACCEPTED, RegionStatus.DEGRADED, RegionStatus.FAILED,
                                        RegionStatus.DEFERRED, RegionStatus.EXCLUDED}),
    RegionStatus.DEGRADED: frozenset({RegionStatus.ACCEPTED, RegionStatus.USER_VERIFIED, RegionStatus.PROCESSING}),
    RegionStatus.FAILED: frozenset({RegionStatus.USER_VERIFIED, RegionStatus.EXCLUDED, RegionStatus.PROCESSING}),
    RegionStatus.DEFERRED: frozenset({RegionStatus.PROCESSING}),
    RegionStatus.ACCEPTED: frozenset({RegionStatus.PROCESSING}),
    RegionStatus.USER_VERIFIED: frozenset({RegionStatus.PROCESSING}),
    RegionStatus.EXCLUDED: frozenset({RegionStatus.PROCESSING}),
}


def can_transition(current: RegionStatus, target: RegionStatus) -> bool:
    return RegionStatus(target) in REGION_TRANSITIONS[RegionStatus(current)]


class RouteId(StrEnum):
    NATIVE_EXTRACTION = "native_extraction"
    FORMAT_CONVERSION = "format_conversion"
    PDF_TAG_EXTRACTION = "pdf_tag_extraction"
    CONTAINER_EXTRACTION = "container_extraction"
    LAYOUT_ANALYSIS = "layout_analysis"
    TABLE_GEOMETRY = "table_geometry"
    TABLE_VLM = "table_vlm"
    HIGH_RES_OCR = "high_res_ocr"
    CHART_NATIVE = "chart_native"
    CHART_VLM = "chart_vlm"
    DIAGRAM_NATIVE = "diagram_native"
    DIAGRAM_GEOMETRY = "diagram_geometry"
    DIAGRAM_VLM = "diagram_vlm"
    SEMANTIC_RELATION_EXTRACTION = "semantic_relation_extraction"
    FORM_EXTRACTION = "form_extraction"
    FORMULA_EXTRACTION = "formula_extraction"
    METADATA_ONLY = "metadata_only"
    IMAGE_DESCRIPTION = "image_description"
    DATASET_LOAD = "dataset_load"
    EXCLUSION = "exclusion"
    MANUAL_REVIEW = "manual_review"


class RelationType(StrEnum):
    """2.9. Unknown stored values are read as `semantic` and never used as evidence (contract 0.4)."""
    CAPTION_OF = "caption_of"
    CONTINUES = "continues"
    REFERENCES = "references"
    FOOTNOTE_OF = "footnote_of"
    ATTACHMENT_OF = "attachment_of"
    CONTAINS = "contains"
    REVISES = "revises"
    DESCRIBES = "describes"
    DIAGRAM_EDGE = "diagram_edge"
    SEMANTIC = "semantic"


class RelationLayer(StrEnum):
    STRUCTURAL = "structural"
    SEMANTIC = "semantic"


class CheckType(StrEnum):
    """7.4 확인 방법 종류 (also `PerformedScope.method`, 6.1)."""
    SCOPE_RESOLUTION = "scope_resolution"
    TARGET_IDENTIFICATION = "target_identification"
    RANKED_SEARCH = "ranked_search"
    EXACT_MATCH_SCAN = "exact_match_scan"
    STRUCTURED_QUERY = "structured_query"
    RANGE_SCAN = "range_scan"
    CONTENT_READ = "content_read"
    RELATION_LOOKUP = "relation_lookup"
    CALCULATION = "calculation"
    CANDIDATE_JUDGMENT = "candidate_judgment"
    REVISION_LINEAGE = "revision_lineage"
    # Beyond the 7.4 list: reading the generated overview and section summaries of the target documents (the read
    # tool's `overview` mode) — an entry point for goals about whole documents, never evidence of its own.
    OVERVIEW_READ = "overview_read"


# 7.4: methods whose completion needs the whole target set checked (exhaustive, nothing unprocessed).
EXHAUSTIVE_CHECK_TYPES = frozenset({CheckType.EXACT_MATCH_SCAN, CheckType.STRUCTURED_QUERY,
                                    CheckType.RANGE_SCAN})
