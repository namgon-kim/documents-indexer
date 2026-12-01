"""Figure bundle (contract 2.5.3).

Candidate data (`figure/1`): `{ text: string, figure_class?: FigureClass, image_object_key?: string,
description?: { text, provenance } }`. `text` is the text found in or about the image (parser OCR, alt text).

`FigureExtension` needs the figure class and the stored region image. Layout parsers only say "figure",
"chart" or "image", which is not one of the classes a figure element may carry (decorative, photo,
text_dense), so first-pass figures keep the common skeleton only; the class and the image key come with the
figure classification and region image routes. Chart-classified regions become `chart` elements there.
"""
from collections.abc import Mapping
from typing import ClassVar

from indexer.contract.capabilities import ElementCapabilities
from indexer.contract.enums import ElementType, FigureClass
from indexer.contract.model import Element, FigureExtension, GeneratedText
from indexer.contract.regions import Candidate, CandidateSchema, Region
from indexer.contract.search import Representation
from indexer.contract.source_units import EvidenceKind
from indexer.element_types.bundle import (
    WHOLE_REGION,
    BuildContext,
    Properties,
    capabilities_of,
    extension_of,
    make_element,
    operations,
    read_extension,
)
from indexer.element_types.identity import ElementKey
from indexer.element_types.represent import RepresentContext, block_chunks

VERSION = "1.0.0"
FIGURE_CLASSES = {FigureClass.DECORATIVE, FigureClass.PHOTO, FigureClass.TEXT_DENSE}


class FigureBundle:
    element_type = ElementType.FIGURE
    extension_version = VERSION
    candidate_schema = CandidateSchema(name="figure", version="1")
    evidence_properties: ClassVar[Mapping[EvidenceKind, tuple[str, ...]]] = {EvidenceKind.IMAGE_TEXT: ("ocr_text",), EvidenceKind.IMAGE_CONTENT: ("description",)}

    def identify(self, candidate: Candidate, region: Region) -> list[ElementKey]:
        return [ElementKey(region.region_key, ElementType.FIGURE, WHOLE_REGION)]

    @staticmethod
    def _extension(candidate: Candidate, context: BuildContext) -> FigureExtension | None:
        data = candidate.data
        figure_class = data.get("figure_class")
        if figure_class not in FIGURE_CLASSES or not data.get("image_object_key"):
            return None
        values = {"figure_class": figure_class, "image_object_key": data["image_object_key"]}
        if "caption" in context.related:
            values["caption_element_id"] = context.related["caption"]
        if data.get("description"):
            values["description"] = GeneratedText.model_validate(data["description"])
        if (data.get("text") or "").strip():
            values["ocr_text"] = data["text"]
        return FigureExtension(**values)

    def build_elements(self, candidate: Candidate, region: Region, context: BuildContext) -> list[Element]:
        data = candidate.data
        extension = self._extension(candidate, context)
        text = "\n".join(part for part in ((data.get("text") or "").strip(),
                                            ((data.get("description") or {}).get("text") or "").strip()) if part)
        return [make_element(context, 0, ElementType.FIGURE, text, region=region,
                             extension=extension_of(ElementType.FIGURE, VERSION, extension) if extension else None)]

    def properties(self, candidate: Candidate) -> Properties:
        data = candidate.data
        produced = [name for name, present in (("ocr_text", (data.get("text") or "").strip()),
                                               ("description", data.get("description")),
                                               ("figure_class", data.get("figure_class"))) if present]
        inferred = ("description",) if "description" in produced else ()
        return Properties(tuple(produced), inferred)

    def evidence_kinds(self) -> list[EvidenceKind]:
        return list(self.evidence_properties)

    def extension(self, element: Element) -> FigureExtension | None:
        return read_extension(element, FigureExtension, lambda version: version.split(".")[0] == "1")

    def capabilities(self, element: Element) -> ElementCapabilities:
        return capabilities_of(element, operations())

    def represent(self, element: Element, context: RepresentContext) -> list[Representation]:
        """The text found in or about the image, with its caption; nothing for an image without text."""
        return block_chunks(element, "\n".join(part for part in (context.caption, element.text) if part), context)
