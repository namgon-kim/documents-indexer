"""Contract 2.4 documents."""
from datetime import date, datetime
from enum import StrEnum

from pydantic import field_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import Actor, CollectionId, ConversationId, DataPolicy, DocumentId
from indexer.contract.ingestion import DocumentSecurityState
from indexer.contract.model_refs import ModelSelection
from indexer.contract.placeholders import CategorySegment


class DocumentFormat(StrEnum):
    PDF = "pdf"
    DOCX = "docx"
    DOC = "doc"
    HWP = "hwp"
    HWPX = "hwpx"
    XLSX = "xlsx"
    XLS = "xls"
    PPTX = "pptx"
    PPT = "ppt"
    CSV = "csv"
    TSV = "tsv"
    JPEG = "jpeg"
    PNG = "png"
    TIFF = "tiff"
    EML = "eml"
    MSG = "msg"
    TNEF = "tnef"
    HTML = "html"
    MARKDOWN = "markdown"
    TXT = "txt"
    UNKNOWN = "unknown"


class Validity(StrEnum):
    EFFECTIVE = "effective"
    SUPERSEDED = "superseded"
    SCHEDULED = "scheduled"
    UNKNOWN = "unknown"


class SourceFile(ContractModel):
    file_name: str
    media_type: str
    size_bytes: int
    sha256: str
    object_key: str


class DocumentParent(ContractModel):
    document_id: DocumentId
    attachment_path: list[str]


class DocumentRetention(ContractModel):
    retention_expires_at: datetime | None
    legal_hold: bool


class Document(ContractModel):
    document_id: DocumentId
    collection_id: CollectionId
    tags: list[str]
    title: str | None
    file: SourceFile
    format: DocumentFormat
    parent: DocumentParent | None = None
    category_segments: list[CategorySegment] | None
    validity: Validity
    effective_date: date | None
    language: str | None
    access_tags: list[str]
    data_policy: DataPolicy
    owner: Actor
    security: DocumentSecurityState
    model_selection: ModelSelection | None = None
    created_at: datetime
    retention: DocumentRetention
    conversation_id: ConversationId | None = None

    @field_validator("owner")
    @classmethod
    def _owner_is_user(cls, owner: Actor) -> Actor:
        """The uploader (request actor) owns every document; the role is fixed at upload (contract 2.4)."""
        if owner.actor_type != "user":
            raise ValueError("document owner must be a user actor")
        return owner
