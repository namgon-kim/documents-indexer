"""Contract 1.10 model references used by other contract types (TaskType, ModelSelection, ModelRef, ModelUsage).

Model registration types (ModelProvider, RegisteredModel, TaskModelDefault ...) live in model_registry.py.
"""
from enum import StrEnum
from typing import Literal

from indexer.contract.base import ContractModel
from indexer.contract.common import ModelId, ProviderId


class TaskType(StrEnum):
    AGENT_REASONING = "agent_reasoning"
    ANSWER_GENERATION = "answer_generation"
    QUERY_REWRITE = "query_rewrite"
    SECURITY_ASSESSMENT = "security_assessment"
    LAYOUT_ANALYSIS = "layout_analysis"
    OCR = "ocr"
    TABLE_RECOGNITION = "table_recognition"
    CHART_RECOGNITION = "chart_recognition"
    DIAGRAM_RECOGNITION = "diagram_recognition"
    FORMULA_RECOGNITION = "formula_recognition"
    IMAGE_DESCRIPTION = "image_description"
    FORM_RECOGNITION = "form_recognition"
    SEMANTIC_RELATION_EXTRACTION = "semantic_relation_extraction"
    TABLE_STRUCTURE_INFERENCE = "table_structure_inference"
    IMAGE_REVIEW = "image_review"  # 3.16 stage a
    TEXT_REVIEW = "text_review"  # 3.16 stage b and typo suggestions
    # Beyond the 1.10 table: the generated representations of a publication (`section_summary`,
    # `document_overview`, 5.1), set by the operator like the other processing tasks users do not choose.
    DOCUMENT_SUMMARIZATION = "document_summarization"
    EMBEDDING = "embedding"
    RERANKING = "reranking"


ModelSelection = dict[TaskType, list[ModelId]]


class ModelRef(ContractModel):
    model_id: ModelId
    model_version: int


class ModelUsage(ContractModel):
    model: ModelRef
    provider_id: ProviderId
    connection_version: int
    provider_model_name: str
    settings_hash: str
    selected_by: Literal["request", "document", "task_default", "fallback"]
