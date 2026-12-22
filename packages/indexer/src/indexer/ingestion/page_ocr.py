"""The OCR of a page document's page reading: what is declared, what a request changes and what is in force
(contract 2.4 `PageOcr`).

Three things are kept apart, as for `source_reading`:
- what was **declared**: `Document.page_ocr`, set at upload and changed only by a retry of a failed document or by a
  reprocess that is published (`apply_change`). It holds statements only;
- what is **in force** for a job (`resolve`): each field from the first source that has it — the request's change,
  the document's declaration, the operator default (`TaskModelDefault(layout_analysis).page_ocr`), the product
  default (`auto`, no `dpi`) — with the source named (`basis`), recorded with the result;
- what the parser **can do** (`check`): the adapter's declaration (`PageOcrSupport`) against what is in force. A
  setting the parser cannot take is refused with the reason, never turned into another one.

Only page documents (PDF, PNG, JPEG) have a page reading; the setting means nothing for other formats.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from indexer.contract.documents import Document, DocumentFormat, PageOcr
from indexer.contract.errors import make_error
from indexer.contract.model_refs import TaskType
from indexer.contract.model_registry import PageOcrSupport
from indexer.ingestion.errors import IngestionError
from indexer.model_gateway import ModelCall

AUTO = "auto"
FORCE = "force"
PAGE_FORMATS = frozenset({DocumentFormat.PDF, DocumentFormat.PNG, DocumentFormat.JPEG})
PRODUCT_DEFAULT = "product_default"


def _invalid(message: str) -> IngestionError:
    return IngestionError(make_error("INVALID_REQUEST", message))


def check_applies(page_ocr: PageOcr | None, document_format: DocumentFormat) -> None:
    """`INVALID_REQUEST` for a declaration this format has nothing to apply it to."""
    if page_ocr is None:
        return
    if page_ocr.model_fields_set and document_format not in PAGE_FORMATS:
        raise _invalid("page_ocr 지정은 PDF·PNG·JPEG 형식에만 쓸 수 있습니다.")
    if page_ocr.dpi is not None and document_format != DocumentFormat.PDF:
        raise _invalid("dpi 지정은 PDF에만 쓸 수 있습니다.")
    if page_ocr.dpi is not None and page_ocr.dpi <= 0:
        raise _invalid("dpi는 양의 정수여야 합니다.")


def _parse(value: PageOcr | Mapping[str, Any] | None) -> PageOcr | None:
    try:
        return value if value is None or isinstance(value, PageOcr) else PageOcr.model_validate(dict(value))
    except ValueError as error:
        raise _invalid("page_ocr 값이 올바르지 않습니다.") from error


def declare(page_ocr: PageOcr | Mapping[str, Any] | None, document_format: DocumentFormat) -> PageOcr | None:
    """The declaration of an upload (None: nothing declared)."""
    declared = _parse(page_ocr)
    check_applies(declared, document_format)
    return declared if declared is not None and declared.model_fields_set else None


def settle(current: PageOcr | None, change: PageOcr | Mapping[str, Any] | str | None,
           document_format: DocumentFormat) -> tuple[PageOcr | None, PageOcr | None]:
    """The declaration a document has after `change` (what the change leaves out stays; `auto` as the whole change
    takes the declaration back) and what the change itself set (None: nothing)."""
    if change is None:
        return current, None
    if change == AUTO:
        return None, None
    wanted = _parse(change)
    values = dict(current.model_dump(exclude_none=True)) if current is not None else {}
    values.update(wanted.model_dump(exclude_none=True) if wanted is not None else {})
    result = PageOcr.model_validate(values) if values else None
    check_applies(result, document_format)
    return result, wanted if wanted is not None and wanted.model_fields_set else None


@dataclass(frozen=True)
class Applied:
    """The page reading in force: each value with the source that decided it. `ocr` and `dpi` mean something only
    when the whole-document parser reads the pages (`whole_document`)."""
    ocr: str
    ocr_basis: str
    dpi: int | None
    dpi_basis: str
    whole_document: bool = False
    whole_document_basis: str = "product_default"

    @property
    def force(self) -> bool:
        return self.whole_document and self.ocr == FORCE

    def to_json(self) -> dict[str, Any]:
        return {"whole_document": {"value": self.whole_document, "basis": self.whole_document_basis},
                "ocr": {"value": self.ocr, "basis": self.ocr_basis},
                "dpi": {"value": self.dpi, "basis": self.dpi_basis}}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Applied":
        whole = data.get("whole_document") or {"value": False, "basis": "product_default"}
        return cls(data["ocr"]["value"], data["ocr"]["basis"], data["dpi"]["value"], data["dpi"]["basis"],
                   bool(whole["value"]), whole["basis"])


def resolve(document_format: DocumentFormat, *, requested: PageOcr | None, document: PageOcr | None,
            operator: PageOcr | None) -> Applied | None:
    """What is in force for the page reading of a document of this format (None: it has no page reading). `requested`
    is what the request's change set, `document` what the document declares (after that change), `operator` the
    default. A field is taken from the first of them that has it."""
    if document_format not in PAGE_FORMATS:
        return None

    def pick(name: str) -> tuple[Any, str]:
        # whether the costly whole-document parser is used is the user's choice for the document, never a default of the
        # operator's: the operator default sets how it reads (`ocr`, `dpi`) once it is asked for
        sources = ((requested, "request"), (document, "document"), (operator, "operator_default"))
        for source, label in sources[:2] if name == "whole_document" else sources:
            value = getattr(source, name) if source is not None else None
            if value is not None:
                return value, label
        return None, PRODUCT_DEFAULT

    whole, whole_basis = pick("whole_document")
    ocr, ocr_basis = pick("ocr")
    dpi, dpi_basis = pick("dpi") if document_format == DocumentFormat.PDF else (None, PRODUCT_DEFAULT)
    return Applied(ocr or AUTO, ocr_basis, dpi, dpi_basis, bool(whole), whole_basis)


def operator_default(gateway: Any) -> PageOcr | None:
    """The operator default of the page reading (`TaskModelDefault(layout_analysis).page_ocr`). A process without a
    model gateway has none."""
    read = getattr(gateway, "operator_page_ocr", None)
    return read() if read is not None else None


def payload_of(settled: PageOcr | None, requested: PageOcr | None) -> dict[str, Any]:
    """What a job carries of a change (`effective` reads it): the declaration the document has once the change is
    published, and the fields the request itself set."""
    return {"page_ocr": settled.to_contract() if settled is not None else {},
            "page_ocr_requested": sorted(requested.model_fields_set) if requested is not None else []}


def effective(document: Document, payload: Mapping[str, Any], operator: PageOcr | None) -> Applied | None:
    """The page OCR in force for a job: the one its reprocess settled (`payload.page_ocr`, empty: none declared, with
    `payload.page_ocr_requested` naming the fields the request itself set), else the document's own."""
    if "page_ocr" in payload:
        raw = payload["page_ocr"]
        declared = PageOcr.model_validate(raw) if raw else None
        asked = set(payload.get("page_ocr_requested", ()))
        requested = PageOcr.model_validate({key: value for key, value in (raw or {}).items() if key in asked}) \
            if asked and raw else None
    else:
        declared, requested = document.page_ocr, None
    return resolve(document.format, requested=requested, document=declared, operator=operator)


def refusal(applied: Applied | None, support: PageOcrSupport) -> IngestionError | None:
    """Why the parser cannot take what is in force, None when it can: forced OCR it does not offer, a `dpi` it does not
    take (`CAPABILITY_UNAVAILABLE`), a `dpi` outside the range it declares (`INVALID_REQUEST`)."""
    if applied is None or not applied.whole_document:
        return None
    problem = support.problem(force=applied.force, dpi=applied.dpi)
    return IngestionError(make_error(*problem)) if problem is not None else None


def check(gateway: Any, document: Document, applied: Applied | None) -> None:
    """Refuse, with the reason, what the parser the decision rules pick for the document now cannot take. Nothing is
    asked of a parser when nothing beyond the default is in force. When no parser can be decided the request is not
    refused for that (the extraction leaves the pages unread as it does without any setting), except that forced OCR
    sends every page outside, which a data policy against external transfer forbids: that is told at once."""
    from indexer.ingestion.routes.layout import error_code

    if applied is None or not applied.whole_document:
        return  # only the whole-document parser is asked for the OCR and the dpi, and sends every page out
    if gateway is None:
        return
    try:
        # The policy asked about is the document's own (the caller combined the requester's into it): the document may
        # not be stored yet (an upload), and one the store does not know counts as denied, so it is not named as a source.
        decision = gateway.decide(ModelCall(task_type=TaskType.LAYOUT_ANALYSIS, data_policy=document.data_policy,
                                            document_selection=document.model_selection, phase="request"))
    except Exception as error:  # gateway errors carry the contract `Error`
        code = error_code(error)
        if code is None:
            raise
        if code == "EXTERNAL_PROCESSING_DISABLED":
            raise IngestionError(make_error(code, "문서의 데이터 정책이 외부 전송을 막아 문서 전체 파서를 쓸 수 없습니다.")) \
                from error
        return
    problem = refusal(applied, gateway.page_ocr_support(decision))
    if problem is not None:
        raise problem
