"""Shared pieces of the tool implementations: run scope, result items, evidence references, document facts.

A tool implementation returns a `ToolRun`: the outcome and performed scope it determined, its output and one
`Item` per piece of content it would provide (the `EvidenceRef` the ledger keeps, the per-tool `ModelView`
content and the `AssessmentItem`s the executor checks before provision, 6.9).
"""
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from indexer.access import DocumentFacts
from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId, EvidenceId, RequestContext, RunId, SnapshotId
from indexer.contract.enums import CheckType
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.model import Element
from indexer.contract.tools import PerformedScope, ToolOutcome
from indexer.contract.values import (
    CheckedRange,
    Continuation,
    ElementPurpose,
    EvidenceRef,
    Provenance,
    QualityStatus,
    SourceLocation,
    TypedValue,
    ValueType,
)
from indexer.element_types.bundle import element_ref
from indexer.security import AssessmentItem
from indexer.store.documents.interface import DocumentStore

EXCERPT_CHARS = 1200
NO_MORE = Continuation(has_more=False, next_cursor=None)
# Numbers in text, also when a unit word follows ("1,200원", "2024년"); not inside identifiers ("ABC123").
NUMBER_TOKEN = re.compile(r"(?<![0-9A-Za-z.,])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


@dataclass(frozen=True)
class RunScope:
    """What a tool call may use besides its input: values fixed at run start (6.1) and the run's own records
    (`calculate` reads ledger evidence and stored query results, 6.8)."""
    run_id: RunId
    snapshot_id: SnapshotId
    request_context: RequestContext
    question: str
    explicit_values: tuple[str, ...] = ()
    evidence: Callable[[EvidenceId], Any] = lambda evidence_id: None  # -> EvidenceItem | None
    tool_result: Callable[[str], dict | None] = lambda tool_call_id: None
    evidence_of_call: Callable[[str], Any] = lambda tool_call_id: None  # the call's ledger evidence
    # Raises `DEADLINE_EXCEEDED` once the call's `deadline_ms` (6.1) has passed; the executor sets it per call and
    # the tools call it inside their bounded loops (elements, rows), so a call stops near its deadline.
    check_deadline: Callable[[], None] = lambda: None


@dataclass
class Item:
    """One provided piece of a result: what the ledger keeps (`evidence`), what the model sees (`content`) and
    the stored content checked before provision (`assess`, per document)."""
    evidence: EvidenceRef | None  # None: shown to the model but not evidence (a relation without usable evidence)
    content: dict[str, Any]
    assess: list[AssessmentItem] = field(default_factory=list)
    generated: bool = False
    confidence: float | None = None
    context_only: bool = False  # surrounding context of a read: shown to the model, not evidence of its own
    documents: list[str] = field(default_factory=list)  # further documents it rests on (a relation's endpoints)
    key: str | None = None  # identity of the item in its tool's output, where an element ref alone is not unique

    def document_ids(self) -> list[str]:
        """Every document the item rests on: its evidence's, its own and those of its check items."""
        found = list(self.evidence.document_ids) if self.evidence is not None else []
        for document in [*self.documents, *(assess.document_id for assess in self.assess)]:
            if document not in found:
                found.append(document)
        return found


@dataclass
class Input:
    """Content a result concludes about without providing it (4.9, 6.9): an exact scan that found nothing in an
    element still concluded from its content. It is checked before provision like an item; when it cannot pass,
    `ranges` (the performed ranges it belongs to) are not a completed check."""
    ranges: list[CheckedRange]
    assess: list[AssessmentItem]
    generation: int | None = None


@dataclass
class ToolRun:
    outcome: ToolOutcome
    performed: PerformedScope
    output: dict[str, Any] | None = None
    items: list[Item] = field(default_factory=list)
    error: Error | None = None
    inputs: list[Input] = field(default_factory=list)


class ToolFailure(Exception):
    """A checked failure of one call (6.9): becomes `outcome = error` (or `unsupported`) with this error."""

    def __init__(self, error: Error, *, unsupported: bool = False):
        super().__init__(f"{error.code}: {error.message}")
        self.error, self.unsupported = error, unsupported


# 6.9 tool error codes (and the 8.7 code a refused reservation uses); other codes are common (1.8).
TOOL_CODES: dict[str, ErrorCategory] = {
    "TOOL_INPUT_INVALID": ErrorCategory.INVALID_REQUEST,
    "CURSOR_INVALID": ErrorCategory.INVALID_REQUEST,
    "QUERY_LIMIT": ErrorCategory.LIMIT_EXCEEDED,
    "SQL_INVALID": ErrorCategory.INVALID_REQUEST,
    "SQL_NOT_ALLOWED": ErrorCategory.INVALID_REQUEST,
    "QUERY_TIMEOUT": ErrorCategory.TIMEOUT,
    "UNIT_MISMATCH": ErrorCategory.INVALID_REQUEST,
    "OPERAND_SOURCE_INVALID": ErrorCategory.INVALID_REQUEST,
}


def tool_error(code: str, message: str) -> Error:
    return make_error(code, message, **({"category": TOOL_CODES[code]} if code in TOOL_CODES else {}))


def fail(code: str, message: str) -> ToolFailure:
    return ToolFailure(tool_error(code, message))


def unsupported(message: str) -> ToolFailure:
    return ToolFailure(make_error("CAPABILITY_UNAVAILABLE", message), unsupported=True)


def performed(method: CheckType, *, conditions: Sequence[str] = (), target: Sequence[CheckedRange] = (),
              completed: Sequence[CheckedRange] = (), unprocessed: Sequence[CheckedRange] = (),
              continuation: Continuation = NO_MORE, exhaustive: bool = False) -> PerformedScope:
    return PerformedScope(method=method, exhaustive=exhaustive, conditions=list(conditions),
                          target_ranges=list(target), completed_ranges=list(completed),
                          unprocessed_ranges=list(unprocessed), continuation=continuation)


def nothing_performed(method: CheckType) -> PerformedScope:
    return performed(method)


# --- values -------------------------------------------------------------------------------------------------


def text_numbers(text: str, limit: int = 20) -> list[TypedValue]:
    """Numbers written in a text, kept with their written form (plan A-03 문장 속 수치). Their unit and scale
    cannot be decided from the text alone, so they are `unconfirmed` (1.6)."""
    values = []
    for match in NUMBER_TOKEN.finditer(text):
        raw = match.group()
        try:
            number = Decimal(raw.replace(",", ""))
        except InvalidOperation:
            continue
        value_type = ValueType.INTEGER if "." not in raw else ValueType.DECIMAL
        values.append(TypedValue(raw=raw, value=number, value_type=value_type, unit_state="unconfirmed"))
        if len(values) >= limit:
            break
    return values


# --- evidence references (1.2) ------------------------------------------------------------------------------


def _hashed(ref: dict[str, Any]) -> str:
    return canonical_hash({key: value for key, value in ref.items() if key != "content_hash"})


def make_evidence(**fields) -> EvidenceRef:
    """An `EvidenceRef` whose `content_hash` covers its kind, snapshot, references, excerpt, values, locations
    and check result (1.2)."""
    draft = EvidenceRef.model_validate({**fields, "content_hash": "sha256:" + "0" * 64})
    data = draft.to_contract()
    return EvidenceRef.model_validate({**data, "content_hash": _hashed(data)})


def purpose_of(element: Element) -> dict[str, str]:
    """What a shown item says of itself to the model when it is not the source's content (it carries no evidence)."""
    return {"purpose": element.purpose.value} if element.purpose == ElementPurpose.NOTICE else {}


def element_evidence(element: Element, snapshot_id: SnapshotId, excerpt: str | None = None,
                     values: list[TypedValue] | None = None) -> EvidenceRef | None:
    """None for a notice (`Element.purpose`): it is shown, never evidence."""
    if element.purpose == ElementPurpose.NOTICE:
        return None
    text = element.text if excerpt is None else excerpt
    return make_evidence(kind="element", document_ids=[element.document_id], element_ref=element_ref(element),
                         snapshot_id=snapshot_id, source_locations=list(element.source_locations),
                         excerpt=text[:EXCERPT_CHARS], values=values if values is not None else text_numbers(text),
                         provenance=element.provenance, quality_status=element.quality_status)


def derived_evidence(kind: str, *, run_id: RunId, tool_call_id: str, snapshot_id: SnapshotId,
                     inputs: Sequence[EvidenceRef], excerpt: str, values: list[TypedValue],
                     provenance: Provenance, quality_status: QualityStatus,
                     source_locations: Sequence[SourceLocation] = (), **extra) -> EvidenceRef:
    documents = sorted({doc for ref in inputs for doc in ref.document_ids} | set(extra.pop("document_ids", ())))
    return make_evidence(kind=kind, document_ids=documents, run_id=run_id, tool_call_id=tool_call_id,
                         inputs=[ref.to_contract() for ref in inputs], snapshot_id=snapshot_id,
                         source_locations=list(source_locations), excerpt=excerpt[:EXCERPT_CHARS], values=values,
                         provenance=provenance, quality_status=quality_status, **extra)


# --- documents ----------------------------------------------------------------------------------------------


class Facts:
    """Current values of documents (4.4 우선 규칙) for the access judgments, read once per use."""

    def __init__(self, documents: DocumentStore):
        self._documents = documents
        self._cache: dict[DocumentId, DocumentFacts | None] = {}

    def get(self, document_id: DocumentId) -> DocumentFacts | None:
        if document_id not in self._cache:
            record = self._documents.get_document(document_id)
            self._cache[document_id] = DocumentFacts(record.document, record.deleted_at) if record else None
        return self._cache[document_id]

    def with_parents(self, document_ids: Iterable[DocumentId]) -> dict[DocumentId, DocumentFacts]:
        found: dict[DocumentId, DocumentFacts] = {}
        for document_id in document_ids:
            facts = self.get(document_id)
            if facts is None:
                continue
            found[document_id] = facts
            if facts.document.parent is not None:
                parent = self.get(facts.document.parent.document_id)
                if parent is not None:
                    found[parent.document_id] = parent
        return found


def accessible(context: RequestContext, facts: Facts, document_ids: Iterable[DocumentId]) -> bool:
    """Every document passes `can_access` with current values (4.9 관계·개체, 파생 결과)."""
    from indexer.access import can_access_all

    ids = sorted(set(document_ids))
    return not ids or can_access_all(context, ids, facts.with_parents(ids))
