"""Assessment items and their content hash (group 1 I-01 구현 결정; contract 3.13).

An item is `{ source_range, evidence_kind, content }`, with the judgment units (`parts`: paragraphs, table rows) its
content is made of, used only when the whole item does not fit in one call. Which target it is is its range, its logical target
(`subject`: `contract.values.AssessmentSubject` — a content unit or a unit label) and its evidence kind; its content
hash only tells whether that target's content changed (#61 review R02). The hashed value is the NFC text, with the
normalization and serialization of the single rule F-01 (`canonical_hash`).
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import AssessmentSubject, Completeness, CoverageGapReason, SourceRange


def assessment_value(evidence_kind: EvidenceKind, text: str) -> dict[str, Any]:
    """The hashed value of one item."""
    return {"evidence_kind": EvidenceKind(evidence_kind), "text": text}


def content_hash(value: Mapping[str, Any]) -> str:
    return canonical_hash(value)


@dataclass(frozen=True)
class AssessmentItem:
    """One item to assess. `content` is what is sent to the assessor."""
    source_range: SourceRange
    evidence_kind: EvidenceKind
    content_hash: str
    content: Mapping[str, Any]
    subject: AssessmentSubject | None = None  # the logical target (none: the range as a whole)
    # The judgment units of the content (3.13 `document` 방식, 호출), in order; empty: it has no smaller unit.
    parts: tuple[str, ...] = ()

    @property
    def document_id(self) -> DocumentId:
        return self.source_range.document_id


def make_item(source_range: SourceRange, evidence_kind: EvidenceKind, value: Mapping[str, Any], *,
              subject: AssessmentSubject | None = None, parts: Sequence[str] = ()) -> AssessmentItem:
    return AssessmentItem(source_range, EvidenceKind(evidence_kind), content_hash(value), dict(value), subject,
                          tuple(parts))


def input_hash(items: Sequence[AssessmentItem]) -> str:
    """What a judgment of `items` sends, as one identity (3.13 재사용): every item's content hash, repeats kept,
    whatever their order. An item added, removed or changed by a character makes it another."""
    return canonical_hash(sorted(item.content_hash for item in items))


def coverage_of(document_id: DocumentId, unconfirmed_unit_ids: Sequence[str]) -> Completeness:
    """`assessment_coverage` (3.13): `complete`, or `partial` with each unconfirmed source unit as a range."""
    if not unconfirmed_unit_ids:
        return Completeness(state="complete", reasons=[])
    return Completeness(state="partial", reasons=[CoverageGapReason.UNPROCESSED], unconfirmed_ranges=[
        SourceRange(document_id=document_id, source_unit_ids=[unit_id]) for unit_id in unconfirmed_unit_ids])
