"""Contract 2.4 documents."""
from datetime import date, datetime
from enum import StrEnum
from typing import Literal

from pydantic import ConfigDict, field_validator

from indexer.contract.base import ContractModel
from indexer.contract.common import Actor, CollectionId, ConversationId, DataPolicy, DocumentId
from indexer.contract.ingestion import DocumentSecurityState
from indexer.contract.model_refs import ModelSelection
from indexer.contract.placeholders import CategorySegment
from indexer.contract.review import RefinementSelection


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


# Legacy Office formats, converted and read as these (3.6 `format_conversion`). The document keeps its own format.
READ_AS: dict[DocumentFormat, DocumentFormat] = {DocumentFormat.DOC: DocumentFormat.DOCX,
                                                 DocumentFormat.XLS: DocumentFormat.XLSX,
                                                 DocumentFormat.PPT: DocumentFormat.PPTX}


def reading_format(document_format: DocumentFormat) -> DocumentFormat:
    """The format the content of a document is read in: its own, except for a converted one."""
    return READ_AS.get(document_format, document_format)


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


TextEncodingName = Literal["utf-8", "cp949", "utf-16-le", "utf-16-be"]
DelimiterChar = Literal[",", "\t", ";", "|"]
HeaderReading = Literal["first_row", "none"]


class SourceReading(ContractModel):
    """Contract 2.4 `source_reading`: how the person who uploaded a text source (TXT, Markdown, CSV, TSV) says it is
    to be read. Only what was declared is here; what was not declared is told from the file (detected) and is
    recorded as such with the processing result, never here. A declared value is applied as it is — it is the
    person's statement, not a finding about the bytes — unless the file contradicts it (a byte order mark of another
    encoding, bytes that do not decode under it): that is an error, not a fallback.

    - `text_encoding`: TXT, Markdown, CSV, TSV (`utf-8`, `cp949` — which holds EUC-KR —, `utf-16-le`, `utf-16-be`);
    - `delimiter`: CSV, TSV;
    - `header`: CSV, TSV. `first_row`: the first record names the columns. `none`: there is no header row. Not
      declared is also read without a header: a header cannot be told from the values.
    """
    model_config = ConfigDict(extra="forbid", frozen=True)

    text_encoding: TextEncodingName | None = None
    delimiter: DelimiterChar | None = None
    header: HeaderReading | None = None


class SourceReadingChange(ContractModel):
    """A request to change `source_reading` (upload excepted: it declares). A field left out keeps what the document
    has; `auto` takes the declaration back, so the file is told again from its bytes."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    text_encoding: TextEncodingName | Literal["auto"] | None = None
    delimiter: DelimiterChar | Literal["auto"] | None = None
    header: HeaderReading | Literal["auto"] | None = None


OcrMode = Literal["auto", "force"]


class PageOcr(ContractModel):
    """Contract 2.4 `page_ocr`: how a page document (PDF, PNG, JPEG) is read. `whole_document`: every page goes to the
    whole-document parser (`layout_analysis`; costly, for complex documents); otherwise the text a PDF stores as text
    is read from the source and only images (pictures, pages that are one picture, image files) go to the image
    parser. `ocr` and `dpi` apply to the whole-document parser only: `auto` reads the pages judged to be scans with
    forced OCR, `force` every page that way; `dpi` is the resolution a page is rendered at (PDF only; the model
    declares its range). A field left out takes the next source in the order of the contract
    (`ingestion.page_ocr.resolve`): never decided here."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    whole_document: bool | None = None
    ocr: OcrMode | None = None
    dpi: int | None = None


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
    source_reading: SourceReading | None = None
    page_ocr: PageOcr | None = None
    refinement: RefinementSelection | None = None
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
