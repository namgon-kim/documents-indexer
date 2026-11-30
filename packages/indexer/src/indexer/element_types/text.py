"""Text bundle (contract 2.3 `text`): body, list, caption, note, page furniture and other text blocks.

Candidate data (`text/1`): `{ text: string, text_role: TextRole, style?: TextStyle }`. No extension; the
common skeleton's `text` and `text_role` are the element (2.3).
"""
from collections.abc import Mapping
from typing import ClassVar

from indexer.contract.capabilities import ElementCapabilities
from indexer.contract.enums import ElementType, TextRole
from indexer.contract.model import Element, TextStyle
from indexer.contract.regions import Candidate, CandidateSchema, Region
from indexer.contract.search import Representation
from indexer.contract.source_units import EvidenceKind
from indexer.element_types.bundle import (
    WHOLE_REGION,
    BuildContext,
    Properties,
    capabilities_of,
    make_element,
    operations,
)
from indexer.element_types.identity import ElementKey
from indexer.element_types.represent import RepresentContext, default_represent


class TextBundle:
    element_type = ElementType.TEXT
    extension_version = None
    candidate_schema = CandidateSchema(name="text", version="1")
    evidence_properties: ClassVar[Mapping[EvidenceKind, tuple[str, ...]]] = {EvidenceKind.BODY_TEXT: ("text",)}

    def identify(self, candidate: Candidate, region: Region) -> list[ElementKey]:
        return [ElementKey(region.region_key, ElementType.TEXT, WHOLE_REGION, TextRole(candidate.data["text_role"]))]

    def build_elements(self, candidate: Candidate, region: Region, context: BuildContext) -> list[Element]:
        data = candidate.data
        style = TextStyle.model_validate(data["style"]) if data.get("style") else None
        return [make_element(context, 0, ElementType.TEXT, data.get("text") or "", text_role=TextRole(data["text_role"]),
                             style=style, region=region)]

    def properties(self, candidate: Candidate) -> Properties:
        return Properties(("text",) if (candidate.data.get("text") or "").strip() else ())

    def evidence_kinds(self) -> list[EvidenceKind]:
        return list(self.evidence_properties)

    def capabilities(self, element: Element) -> ElementCapabilities:
        """Plain text supports no structured operation (2.7: nothing unsupported is registered as available)."""
        return capabilities_of(element, operations())

    def represent(self, element: Element, context: RepresentContext) -> list[Representation]:
        return default_represent(element, context)
