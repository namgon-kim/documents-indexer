"""Assessment items and their content hash (group 1 I-01 구현 결정; contract 3.13 판별 여부와 재사용).

An item is `{ source_range, evidence_kind, content }` at the size of what is provided (one element, or one part of
an element: a table's row block). Its identity (which target it is) is its range, its logical target
(`subject`: `contract.values.AssessmentSubject` — an element or a part of it, a generated text, a unit label) and
its evidence kind; its content hash only tells whether that target's content changed (#61 review R02). Which
values of the content enter the hash is decided here only, per evidence kind, so the assessment record (I-01),
the pre-provision check (F-10 / I-04) and the publication keys (I-03) compute the same key; normalization and
serialization are the single rule of F-01 (`canonical_hash`):

- text kinds (`body_text`, `image_text`, `image_content`, `chart_value`, `formula` …): the NFC text;
- `table_value`: a table part's cells (position, spans, header mark, shown text, stored value) when the cells are
  known, otherwise the table markup and text, and apart the context they are read in (`context`: the column
  headers in force where the part starts, #61 review R09-1, R09-3), so a part whose headers change is assessed
  again;
- image kinds also carry the image byte hash (`asset_id`, a file-byte hash outside the F-01 rule) when the
  item is an image.
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import AssessmentSubject, Completeness, CoverageGapReason, SourceRange

_IMAGE_KINDS = frozenset({EvidenceKind.IMAGE_TEXT, EvidenceKind.IMAGE_CONTENT})


def assessment_value(evidence_kind: EvidenceKind, *, text: str | None = None,
                     table_cells: Sequence[Sequence[Any]] | None = None, markup: str | None = None,
                     image_sha256: str | None = None, table_context: Mapping[str, Any] | None = None
                     ) -> dict[str, Any]:
    """The hashed value of one item (the per-kind choice above). `table_cells`: rows of
    `security.elements.TableCell`; `table_context`: what is in force where the part starts (`band`, `band_open`,
    `reaching`)."""
    kind = EvidenceKind(evidence_kind)
    value: dict[str, Any] = {"evidence_kind": kind}
    if kind == EvidenceKind.TABLE_VALUE and table_cells is not None:
        value["cells"] = [list(cell) for cell in table_cells]
        band, reaching = (list((table_context or {}).get(key) or ()) for key in ("band", "reaching"))
        if band or reaching:
            value["context"] = {"band": [list(cell) for cell in band],
                                "band_open": bool((table_context or {}).get("band_open")),
                                "reaching": [list(cell) for cell in reaching]}
    elif kind == EvidenceKind.TABLE_VALUE:
        value["markup"], value["text"] = markup or "", text or ""
    else:
        value["text"] = text or ""
    if kind in _IMAGE_KINDS and image_sha256:
        value["image_sha256"] = image_sha256
    return value


def content_hash(value: Mapping[str, Any]) -> str:
    return canonical_hash(value)


@dataclass(frozen=True)
class AssessmentItem:
    """One item to check or assess. `content` is the stored content sent to the assessor; `None` means the
    content is not stored, so the item can only be withheld (group 1 I-04, no re-parsing during a question)."""
    source_range: SourceRange
    evidence_kind: EvidenceKind
    content_hash: str
    content: Mapping[str, Any] | None = None
    subject: AssessmentSubject | None = None  # the logical target (none: the range as a whole)

    @property
    def document_id(self) -> DocumentId:
        return self.source_range.document_id

    @property
    def bundle(self) -> tuple[str, ...]:
        """Processing unit (page, sheet, slide, section) the item is assessed with (3.13 처리 단위)."""
        return tuple(self.source_range.source_unit_ids or ())


def make_item(source_range: SourceRange, evidence_kind: EvidenceKind, value: Mapping[str, Any], *,
              stored: bool = True, subject: AssessmentSubject | None = None) -> AssessmentItem:
    return AssessmentItem(source_range, EvidenceKind(evidence_kind), content_hash(value),
                          dict(value) if stored else None, subject)


def content_size(item: AssessmentItem) -> int:
    """Characters of an item's content sent to the assessor (0 for an item without stored content)."""
    content = item.content or {}
    if "cells" in content:  # `TableCell` rows: the shown text and the stored value
        context = content.get("context") or {}
        return sum(len(str(cell[4] or "")) + len(str(cell[5] or ""))
                   for cell in [*context.get("band", ()), *context.get("reaching", ()), *content["cells"]])
    return sum(len(str(content.get(key) or "")) for key in ("text", "markup"))



def coverage_of(document_id: DocumentId, unconfirmed_unit_ids: Sequence[str]) -> Completeness:
    """`assessment_coverage` (3.13): `complete`, or `partial` with each unconfirmed source unit as a range."""
    if not unconfirmed_unit_ids:
        return Completeness(state="complete", reasons=[])
    return Completeness(state="partial", reasons=[CoverageGapReason.UNPROCESSED], unconfirmed_ranges=[
        SourceRange(document_id=document_id, source_unit_ids=[unit_id]) for unit_id in unconfirmed_unit_ids])
