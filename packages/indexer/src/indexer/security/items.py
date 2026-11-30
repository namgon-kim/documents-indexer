"""Assessment items and their content hash (group 1 I-01 구현 결정; contract 3.13 판별 여부와 재사용).

An item is `{ source_range, evidence_kind, content }` at the size of what is provided (1-A: one legacy
element). Which values of the content enter the hash is decided here only, per evidence kind, so the
assessment record (I-01), the pre-provision check (F-10 / I-04) and the publication keys (I-03) compute the
same key; normalization and serialization are the single rule of F-01 (`canonical_hash`):

- text kinds (`body_text`, `image_text`, `image_content`, `chart_value`, `formula` …): the NFC text;
- `table_value`: the cell positions and values when the cells are known, otherwise the table markup and text;
- image kinds also carry the image byte hash (`asset_id`, a file-byte hash outside the F-01 rule) when the
  item is an image.
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import SourceRange
from indexer.element_types.identity import legacy_evidence_kind, legacy_source_range

_IMAGE_KINDS = frozenset({EvidenceKind.IMAGE_TEXT, EvidenceKind.IMAGE_CONTENT})


def assessment_value(evidence_kind: EvidenceKind, *, text: str | None = None,
                     cells: Sequence[tuple[str, str]] | None = None, markup: str | None = None,
                     image_sha256: str | None = None) -> dict[str, Any]:
    """The hashed value of one item (the per-kind choice above)."""
    kind = EvidenceKind(evidence_kind)
    value: dict[str, Any] = {"evidence_kind": kind}
    if kind == EvidenceKind.TABLE_VALUE and cells is not None:
        value["cells"] = [[str(address), str(cell)] for address, cell in cells]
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

    @property
    def document_id(self) -> DocumentId:
        return self.source_range.document_id

    @property
    def bundle(self) -> tuple[str, ...]:
        """Processing unit (page, sheet, slide, section) the item is assessed with (3.13 처리 단위)."""
        return tuple(self.source_range.source_unit_ids or ())


def make_item(source_range: SourceRange, evidence_kind: EvidenceKind, value: Mapping[str, Any], *,
              stored: bool = True) -> AssessmentItem:
    return AssessmentItem(source_range, EvidenceKind(evidence_kind), content_hash(value),
                          dict(value) if stored else None)


def legacy_element_item(document_id: DocumentId, element: Mapping[str, Any], *,
                        sheet_names: Sequence[str] = ()) -> AssessmentItem:
    """The item of one legacy element (1-A provision unit), keyed by the F-07 source range."""
    kind = legacy_evidence_kind(element)
    region = element.get("xlsx_region") if isinstance(element.get("xlsx_region"), Mapping) else {}
    cells = ([(part.get("address"), part.get("text")) for part in region["cells"]]
             if isinstance(region.get("cells"), list) else None)
    value = assessment_value(kind, text=element.get("text"), cells=cells, markup=element.get("html"),
                             image_sha256=element.get("asset_id"))
    return make_item(legacy_source_range(document_id, element, sheet_names=sheet_names), kind, value)
