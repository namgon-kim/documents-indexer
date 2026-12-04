"""Contract 1.10 model registration: providers, registered models, availability and task defaults."""
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import field_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import Actor, ModelId, ProviderId
from indexer.contract.errors import Error
from indexer.contract.model_refs import TaskType


class ModelProvider(ContractModel):
    provider_id: ProviderId
    provider_kind: str
    display_name: str
    base_url: str
    credential_ref: str | None
    data_location: Literal["external", "local"]
    enabled: bool
    connection_version: int
    updated_at: datetime


class ModelType(StrEnum):
    LLM = "llm"
    EMBEDDING = "embedding"
    RERANKER = "reranker"
    DOCUMENT_PARSER = "document_parser"
    OCR = "ocr"
    VLM = "vlm"


class ModelCapability(StrEnum):
    TEXT_GENERATION = "text_generation"
    STRUCTURED_OUTPUT = "structured_output"
    IMAGE_INPUT = "image_input"
    DOCUMENT_EMBEDDING = "document_embedding"
    QUERY_EMBEDDING = "query_embedding"
    RERANKING = "reranking"
    LAYOUT_ANALYSIS = "layout_analysis"
    TABLE_RECOGNITION = "table_recognition"
    TEXT_RECOGNITION = "text_recognition"
    CHART_RECOGNITION = "chart_recognition"
    DIAGRAM_RECOGNITION = "diagram_recognition"
    FORMULA_RECOGNITION = "formula_recognition"
    IMAGE_DESCRIPTION = "image_description"


class ModelAvailability(ContractModel):
    state: Literal["ready", "disabled", "misconfigured"]
    checked_at: datetime | None
    error: Error | None = None


class RegisteredModel(ContractModel):
    model_id: ModelId
    model_version: int
    provider_id: ProviderId
    model_type: ModelType
    provider_model_name: str
    display_name: str
    settings: dict[str, str | int | float | bool]
    capabilities: list[ModelCapability]
    enabled: bool
    availability: ModelAvailability
    settings_hash: str

    @field_validator("capabilities", mode="before")
    @classmethod
    def _ignore_unknown_capabilities(cls, value):
        """Unknown capability values are ignored (contract 1.10, 0.4 stored-record fallback)."""
        known = {item.value for item in ModelCapability}
        return [item for item in value if str(item) in known] if isinstance(value, list) else value


class TaskModelDefault(ContractModel):
    task_type: TaskType
    model_id: ModelId
    fallback_model_ids: list[ModelId]
    updated_by: Actor
    updated_at: datetime


# Task type → accepted model types and required capabilities (contract 1.10 TaskType table).
TASK_MODEL_REQUIREMENTS: dict[TaskType, tuple[frozenset[ModelType], frozenset[ModelCapability]]] = {
    TaskType.AGENT_REASONING: (frozenset({ModelType.LLM}),
                               frozenset({ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT})),
    TaskType.ANSWER_GENERATION: (frozenset({ModelType.LLM}), frozenset({ModelCapability.TEXT_GENERATION})),
    TaskType.QUERY_REWRITE: (frozenset({ModelType.LLM}), frozenset({ModelCapability.TEXT_GENERATION})),
    TaskType.SECURITY_ASSESSMENT: (frozenset({ModelType.LLM}),
                                   frozenset({ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT})),
    TaskType.LAYOUT_ANALYSIS: (frozenset({ModelType.DOCUMENT_PARSER}), frozenset({ModelCapability.LAYOUT_ANALYSIS})),
    TaskType.OCR: (frozenset({ModelType.OCR, ModelType.DOCUMENT_PARSER}),
                   frozenset({ModelCapability.TEXT_RECOGNITION})),
    TaskType.TABLE_RECOGNITION: (frozenset({ModelType.VLM}), frozenset({ModelCapability.TABLE_RECOGNITION})),
    TaskType.CHART_RECOGNITION: (frozenset({ModelType.VLM}), frozenset({ModelCapability.CHART_RECOGNITION})),
    TaskType.DIAGRAM_RECOGNITION: (frozenset({ModelType.VLM}), frozenset({ModelCapability.DIAGRAM_RECOGNITION})),
    TaskType.FORMULA_RECOGNITION: (frozenset({ModelType.OCR, ModelType.VLM}),
                                   frozenset({ModelCapability.FORMULA_RECOGNITION})),
    TaskType.IMAGE_DESCRIPTION: (frozenset({ModelType.VLM}), frozenset({ModelCapability.IMAGE_DESCRIPTION})),
    TaskType.FORM_RECOGNITION: (frozenset({ModelType.VLM}),
                                frozenset({ModelCapability.IMAGE_INPUT, ModelCapability.STRUCTURED_OUTPUT})),
    TaskType.SEMANTIC_RELATION_EXTRACTION: (frozenset({ModelType.LLM}), frozenset({
        ModelCapability.TEXT_GENERATION, ModelCapability.STRUCTURED_OUTPUT})),
    TaskType.TABLE_STRUCTURE_INFERENCE: (frozenset({ModelType.LLM}), frozenset({ModelCapability.STRUCTURED_OUTPUT})),
    TaskType.DOCUMENT_SUMMARIZATION: (frozenset({ModelType.LLM}), frozenset({ModelCapability.TEXT_GENERATION})),
    TaskType.EMBEDDING: (frozenset({ModelType.EMBEDDING}),
                         frozenset({ModelCapability.DOCUMENT_EMBEDDING, ModelCapability.QUERY_EMBEDDING})),
    TaskType.RERANKING: (frozenset({ModelType.RERANKER}), frozenset({ModelCapability.RERANKING})),
}
