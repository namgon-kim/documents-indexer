"""Section bundle (contract 2.5.1).

Candidate data (`section/1`): `{ title, level, level_origin: source | parser | inferred, number_label?,
parents: string[], page_range?: { start, end } }`. The document-level hierarchy (`headings.resolve_hierarchy`)
gives the level and the parent path; the `ElementId` comes from the parent section path, number label and
title (2.6), so moving a section under another parent gives it a new id.
"""
from collections.abc import Mapping
from typing import ClassVar

from indexer.contract.capabilities import ElementCapabilities
from indexer.contract.enums import ElementType
from indexer.contract.model import Element, PageRange, SectionExtension
from indexer.contract.regions import Candidate, CandidateSchema, Region
from indexer.contract.search import Representation
from indexer.contract.source_units import EvidenceKind
from indexer.element_types.bundle import (
    BuildContext,
    Properties,
    capabilities_of,
    extension_of,
    make_element,
    operations,
    read_extension,
)
from indexer.element_types.identity import SectionKey
from indexer.element_types.represent import RepresentContext, section_represent

VERSION = "1.0.0"


class SectionBundle:
    element_type = ElementType.SECTION
    extension_version = VERSION
    candidate_schema = CandidateSchema(name="section", version="1")
    evidence_properties: ClassVar[Mapping[EvidenceKind, tuple[str, ...]]] = {EvidenceKind.BODY_TEXT: ("text", "level")}

    def identify(self, candidate: Candidate, region: Region) -> list[SectionKey]:
        data = candidate.data
        return [SectionKey(title=data["title"], number_label=data.get("number_label"),
                           parents=tuple(data.get("parents", ())))]

    def build_elements(self, candidate: Candidate, region: Region, context: BuildContext) -> list[Element]:
        data = candidate.data
        extension = SectionExtension(level=data["level"], title=data["title"],
                                     **({"number_label": data["number_label"]} if data.get("number_label") else {}),
                                     **({"page_range": PageRange(**data["page_range"])} if data.get("page_range")
                                        else {}))
        return [make_element(context, 0, ElementType.SECTION, data["title"], region=region,
                             extension=extension_of(ElementType.SECTION, VERSION, extension))]

    def properties(self, candidate: Candidate) -> Properties:
        inferred = ("level",) if candidate.data.get("level_origin") == "inferred" else ()
        return Properties(("text", "level"), inferred)

    def evidence_kinds(self) -> list[EvidenceKind]:
        return list(self.evidence_properties)

    def extension(self, element: Element) -> SectionExtension | None:
        return read_extension(element, SectionExtension, lambda version: version.split(".")[0] == "1")

    def capabilities(self, element: Element) -> ElementCapabilities:
        return capabilities_of(element, operations())

    def represent(self, element: Element, context: RepresentContext) -> list[Representation]:
        return section_represent(element, context)
