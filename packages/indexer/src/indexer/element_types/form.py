"""Form bundle (contract 2.5.6), minimal.

Candidate data (`form_fields/1`): `{ form_state: blank | filled | unknown, fields: [{ label, field_kind,
value?: TypedValue, check_state? }] }`. Field ids are `ElementId`-form keys of the form region and the field
label (2.1: fields can be mention and relation endpoints), numbered by occurrence for repeated labels.
An unconfirmed check state stays `unknown` (2.5.6). No first-pass parser route produces form candidates yet;
the bundle is the target of the form extraction route.
"""
from collections.abc import Mapping
from typing import ClassVar

from indexer.contract.capabilities import CapabilityState, ElementCapabilities
from indexer.contract.enums import ElementType
from indexer.contract.model import Element, FormExtension, FormField
from indexer.contract.regions import Candidate, CandidateSchema, Region
from indexer.contract.search import Representation
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import ESTABLISHING_QUALITY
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
from indexer.element_types.identity import ElementKey, element_ids
from indexer.element_types.represent import RepresentContext, default_represent

VERSION = "1.0.0"


def _field_text(field: FormField) -> str:
    if field.check_state is not None:
        return f"{field.label}: {field.check_state}"
    if field.value is not None and field.value.raw:
        return f"{field.label}: {field.value.raw}"
    return field.label


class FormBundle:
    element_type = ElementType.FORM
    extension_version = VERSION
    candidate_schema = CandidateSchema(name="form_fields", version="1")
    evidence_properties: ClassVar[Mapping[EvidenceKind, tuple[str, ...]]] = {EvidenceKind.FORM_VALUE: ("fields",)}

    def identify(self, candidate: Candidate, region: Region) -> list[ElementKey]:
        return [ElementKey(region.region_key, ElementType.FORM, WHOLE_REGION)]

    def build_elements(self, candidate: Candidate, region: Region, context: BuildContext) -> list[Element]:
        data = candidate.data
        raw_fields = data.get("fields") or []
        ids = element_ids([ElementKey(region.region_key, ElementType.FORM, {"form_field": field["label"]})
                           for field in raw_fields])
        fields = [FormField.model_validate({**field, "field_id": field_id, "provenance": context.provenance})
                  for field, field_id in zip(raw_fields, ids, strict=True)]
        extension = FormExtension(form_state=data.get("form_state", "unknown"), fields=fields)
        return [make_element(context, 0, ElementType.FORM, "\n".join(_field_text(field) for field in fields),
                             region=region, extension=extension_of(ElementType.FORM, VERSION, extension))]

    def properties(self, candidate: Candidate) -> Properties:
        return Properties(("text", "fields") if candidate.data.get("fields") else ())

    def evidence_kinds(self) -> list[EvidenceKind]:
        return list(self.evidence_properties)

    def extension(self, element: Element) -> FormExtension | None:
        return read_extension(element, FormExtension, lambda version: version.split(".")[0] == "1")

    def capabilities(self, element: Element) -> ElementCapabilities:
        extension = self.extension(element)
        if extension is None or not extension.fields:
            return capabilities_of(element, operations())
        state = (CapabilityState.AVAILABLE if element.quality_status in ESTABLISHING_QUALITY
                 else (CapabilityState.LIMITED, ["fields_unverified"]))
        return capabilities_of(element, operations(enumerate=state, exact_lookup=state))

    def represent(self, element: Element, context: RepresentContext) -> list[Representation]:
        return default_represent(element, context)
