"""Contract 3.2 `SourceUnitKind` and 3.4 `EvidenceKind` enumerations.

They replace the string stand-ins of `placeholders` (which re-exports them), so stored records and requests
with values outside the contract enumerations are rejected. Neither type is in the contract 0.4 list of
read-fallback enumerations.
"""
from enum import StrEnum


class SourceUnitKind(StrEnum):
    PAGE = "page"
    SHEET = "sheet"
    SLIDE = "slide"
    SECTION = "section"
    ATTACHMENT = "attachment"
    EMBEDDED_OBJECT = "embedded_object"
    MAIL_BODY = "mail_body"
    WHOLE_FILE = "whole_file"


class EvidenceKind(StrEnum):
    BODY_TEXT = "body_text"
    TABLE_VALUE = "table_value"
    TABLE_STRUCTURE = "table_structure"
    CHART_VALUE = "chart_value"
    DIAGRAM_CONNECTION = "diagram_connection"
    IMAGE_TEXT = "image_text"
    IMAGE_CONTENT = "image_content"
    FORM_VALUE = "form_value"
    FORMULA = "formula"
    DATASET_ROW = "dataset_row"
    ENTITY_MENTION = "entity_mention"
    ATTACHMENT_CONTENT = "attachment_content"
