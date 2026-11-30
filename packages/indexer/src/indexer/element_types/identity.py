"""`SourceUnitId` and `ElementId` rules (plan F-07; contract 1.1, 2.6, 3.2).

This is the single place these identifiers are computed. The type bundles (`identify`, contract 2.7), the
security assessment keys (group 1 I-01) and the publication keys call the same functions, so an assessment
record or a citation stays valid across reprocessing (no separate mapping table).

SourceUnitId (contract 3.2 leaves the format to the implementation)
    A deterministic digest of `document_id`, unit kind and ordinal (1-based source order): unique in the
    document and stable for the source file.

ElementId (contract 2.6: region + role in region + position in region)
    The input is the `Region.region_key` (3.5), the role (contract element type with its text role) and the
    position key the type bundle chooses (for example the cell range, the normalized bounding box rounded to
    1/1000, the paragraph path, or the text digest). Sections use the parent section path, number label and
    title instead (2.6). Elements with the same key are told apart by their occurrence order. List positions
    and reading order are never used (contract 1.1, 2.5 `order`), so inserting or removing other elements on
    reprocessing keeps the id of an element whose key is unchanged.
"""
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId, ElementId, Generation, SourceUnitId
from indexer.contract.placeholders import ElementType
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import BoundingBox, ElementRef

IDENTITY_VERSION = "1"
_POSITION_DIGITS = 3
SECTION = ElementType("section")


def _digest(value: Any, length: int = 32) -> str:
    return canonical_hash(value).removeprefix("sha256:")[:length]


def source_unit_id(document_id: DocumentId, unit_kind: SourceUnitKind, ordinal: int) -> SourceUnitId:
    if type(ordinal) is not int or ordinal < 1:
        raise ValueError("source unit ordinal starts at 1 (contract 3.2)")
    return SourceUnitId("su_" + _digest({"scheme": "source_unit", "version": IDENTITY_VERSION,
                                          "document_id": document_id, "unit_kind": SourceUnitKind(unit_kind),
                                          "ordinal": ordinal}))


# --- Position keys --------------------------------------------------------------------------------------


def bbox_position(bbox: BoundingBox) -> dict[str, Any]:
    """Position key of a normalized bounding box, rounded so re-detection jitter keeps the key."""
    return {"bbox": [round(value, _POSITION_DIGITS) for value in (bbox.x0, bbox.y0, bbox.x1, bbox.y1)]}


def text_position(text: str) -> dict[str, Any]:
    """Position key of an element with no structural position: its text digest."""
    return {"text": canonical_hash(text)}


# --- ElementId ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ElementKey:
    """2.6 input of a non-section element: region + role in region + position in region."""
    region_key: str
    element_type: ElementType
    position: Mapping[str, Any]
    text_role: str | None = None

    def identity(self) -> dict[str, Any]:
        if self.element_type == SECTION:
            raise ValueError("sections are identified by SectionKey (contract 2.6)")
        return {"region": self.region_key, "role": [self.element_type, self.text_role],
                "position": dict(self.position)}


@dataclass(frozen=True)
class SectionKey:
    """2.6 input of a section: parent section path and its own number label and title."""
    title: str
    number_label: str | None = None
    parents: Sequence[str] = field(default_factory=tuple)
    element_type: ElementType = SECTION

    def identity(self) -> dict[str, Any]:
        return {"role": [SECTION, None],
                "section": {"parents": [str(part) for part in self.parents], "number_label": self.number_label,
                            "title": self.title}}


def element_ids(keys: Sequence[ElementKey | SectionKey]) -> list[ElementId]:
    """`ElementId` of each element of one document, in the given order (contract 2.6).

    Needs every key of the document: same-key elements are numbered by occurrence. Raises when two ids would
    collide (the document-wide uniqueness of 2.6).
    """
    seen: Counter[str] = Counter()
    ids: list[ElementId] = []
    for key in keys:
        digest = canonical_hash(key.identity())
        ids.append(ElementId("el_" + _digest({"scheme": "element", "version": IDENTITY_VERSION,
                                              "key": digest, "occurrence": seen[digest]})))
        seen[digest] += 1
    if len(set(ids)) != len(ids):
        raise ValueError("element identifiers collide in the document")
    return ids


def element_refs(document_id: DocumentId, generation: Generation,
                 keys: Sequence[ElementKey | SectionKey]) -> list[ElementRef]:
    """Contract 1.2 `ElementRef` of each element of the document generation."""
    return [ElementRef(document_id=document_id, generation=generation, element_id=element_id,
                       element_type=key.element_type)
            for element_id, key in zip(element_ids(keys), keys, strict=True)]
