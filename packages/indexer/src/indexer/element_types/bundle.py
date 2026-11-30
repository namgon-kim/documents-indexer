"""`TypeBundle` interface and registration (contract 2.7, 11.1 `element_types`).

Methods implemented now: `build_elements`, `identify`, `represent` (5.1, `represent` module), `evidence_kinds`,
`capabilities`, plus `properties`
(which candidate properties were produced and which of them were inferred, the input of the region's verified
and unverified properties, 3.5) and `evidence_properties` (the properties that establish each evidence kind,
used for `EvidenceCoverage`, 3.4). `read_view` (6.4), `classify`, `validate` and `cross_check` (3.7) arrive with
their contract sections and routes; registration checks what exists.

`identify` returns the 2.6 key of each element the candidate builds (`identity.ElementKey`/`SectionKey`), in
the order `build_elements` emits them. `identity.element_ids` turns all keys of a document into `ElementId`s
at once, because same-key elements are numbered by occurrence across the document; the builder passes the ids
back in `BuildContext.element_ids`.
"""
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from indexer.contract.capabilities import CapabilityState, ElementCapabilities, Operation, OperationState
from indexer.contract.common import DocumentId, ElementId, Generation
from indexer.contract.enums import ElementType
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.model import EXTENSION_TYPES, Element, ElementExtension
from indexer.contract.regions import Candidate, CandidateSchema, Region
from indexer.contract.search import Representation
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import ElementRef, Provenance, QualityStatus, SourceLocation
from indexer.element_types.identity import ElementKey, SectionKey
from indexer.element_types.represent import RepresentContext

_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
WHOLE_REGION = {"part": "whole"}  # position key of the one element a region yields


@dataclass(frozen=True)
class BuildContext:
    """What the builder resolved for one candidate: ids from `identify`, the parent section, reading order,
    locations and the provenance/quality derived from the region (3.5)."""
    document_id: DocumentId
    generation: Generation
    element_ids: tuple[ElementId, ...]
    parent_element_id: ElementId | None
    order: int
    source_locations: tuple[SourceLocation, ...]
    provenance: Provenance
    quality_status: QualityStatus
    related: Mapping[str, ElementId] = field(default_factory=dict)  # e.g. {"caption": caption element id}


@dataclass(frozen=True)
class Properties:
    produced: tuple[str, ...]
    inferred: tuple[str, ...] = ()


@runtime_checkable
class TypeBundle(Protocol):
    element_type: ElementType
    extension_version: str | None
    candidate_schema: CandidateSchema
    evidence_properties: Mapping[EvidenceKind, tuple[str, ...]]

    def identify(self, candidate: Candidate, region: Region) -> list[ElementKey | SectionKey]: ...

    def build_elements(self, candidate: Candidate, region: Region, context: BuildContext) -> list[Element]: ...

    def properties(self, candidate: Candidate) -> Properties: ...

    def evidence_kinds(self) -> list[EvidenceKind]: ...

    def capabilities(self, element: Element) -> ElementCapabilities: ...

    def represent(self, element: Element, context: RepresentContext) -> list[Representation]: ...


REQUIRED_METHODS = ("identify", "build_elements", "properties", "evidence_kinds", "capabilities", "represent")


class TypeBundleError(Exception):
    """Registration check failed (`TYPE_BUNDLE_INVALID`, contract 3.15); the previous registration stays."""

    def __init__(self, message: str):
        super().__init__(message)
        self.error = make_error("TYPE_BUNDLE_INVALID", message, category=ErrorCategory.INVALID_REQUEST)


def check_bundle(bundle: object) -> None:
    element_type = getattr(bundle, "element_type", None)
    if not isinstance(element_type, ElementType):
        raise TypeBundleError("bundle element_type must be a contract ElementType")
    missing = [name for name in REQUIRED_METHODS if not callable(getattr(bundle, name, None))]
    if missing:
        raise TypeBundleError(f"{element_type} bundle lacks required methods: {', '.join(missing)}")
    version = getattr(bundle, "extension_version", None)
    if element_type in EXTENSION_TYPES:
        if not isinstance(version, str) or not _SEMVER.match(version):
            raise TypeBundleError(f"{element_type} bundle must declare a semantic extension version")
    elif version is not None:
        raise TypeBundleError(f"{element_type} has no extension type (2.5)")
    if not isinstance(getattr(bundle, "candidate_schema", None), CandidateSchema):
        raise TypeBundleError(f"{element_type} bundle must declare its candidate schema")
    kinds = bundle.evidence_kinds()
    if not kinds or not all(isinstance(kind, EvidenceKind) for kind in kinds):
        raise TypeBundleError(f"{element_type} bundle must declare its evidence kinds")
    if set(getattr(bundle, "evidence_properties", {})) != set(kinds):
        raise TypeBundleError(f"{element_type} bundle must name the properties of each evidence kind")


class BundleRegistry:
    def __init__(self):
        self._bundles: dict[ElementType, TypeBundle] = {}

    def register(self, bundle: TypeBundle) -> None:
        check_bundle(bundle)
        self._bundles[bundle.element_type] = bundle

    def get(self, element_type: ElementType | str) -> TypeBundle | None:
        return self._bundles.get(element_type) if element_type in ElementType._value2member_map_ else None

    def __getitem__(self, element_type: ElementType) -> TypeBundle:
        bundle = self.get(element_type)
        if bundle is None:
            raise KeyError(f"no bundle registered for {element_type}")
        return bundle

    def element_types(self) -> list[ElementType]:
        return list(self._bundles)

    def extension_versions(self) -> dict[ElementType, str]:
        return {element_type: bundle.extension_version for element_type, bundle in self._bundles.items()
                if bundle.extension_version is not None}

    def evidence_kinds(self) -> list[EvidenceKind]:
        found = {kind for bundle in self._bundles.values() for kind in bundle.evidence_kinds()}
        return [kind for kind in EvidenceKind if kind in found]


# --- Helpers shared by the bundles ---------------------------------------------------------------------


def operations(**states: CapabilityState | tuple[CapabilityState, list[str]]) -> dict[Operation, OperationState]:
    """Every operation, `unsupported` unless given: `operations(enumerate=AVAILABLE, filter=(LIMITED, [...]))`."""
    result = {}
    for operation in Operation:
        value = states.get(operation.value, CapabilityState.UNSUPPORTED)
        state, limitations = value if isinstance(value, tuple) else (value, [])
        result[operation] = OperationState(state=state, limitations=limitations)
    return result


def element_ref(element: Element) -> ElementRef:
    return ElementRef(document_id=element.document_id, generation=element.generation,
                      element_id=element.element_id, element_type=element.element_type)


def capabilities_of(element: Element, ops: dict[Operation, OperationState]) -> ElementCapabilities:
    return ElementCapabilities(element_ref=element_ref(element), operations=ops)


def read_extension[T](element: Element, model: type[T], version_ok: Callable[[str], bool]) -> T | None:
    """The typed extension data, or None when absent or of a version the bundle does not read (2.2)."""
    extension = element.extension
    if extension is None or not version_ok(extension.version):
        return None
    return model.model_validate(extension.data)


def extension_of(element_type: ElementType, version: str, data) -> ElementExtension:
    return ElementExtension(type=element_type, version=version, data=data.to_contract())


def make_element(context: BuildContext, index: int, element_type: ElementType, text: str, *,
                 text_role=None, style=None, region: Region | None = None,
                 extension: ElementExtension | None = None) -> Element:
    values = {"element_id": context.element_ids[index], "document_id": context.document_id,
              "generation": context.generation, "element_type": element_type,
              "parent_element_id": context.parent_element_id, "order": context.order, "text": text,
              "source_locations": list(context.source_locations),
              "region_ids": [region.region_id] if region else [], "provenance": context.provenance,
              "quality_status": context.quality_status}
    if text_role is not None:
        values["text_role"] = text_role
    if style is not None:
        values["style"] = style
    if extension is not None:
        values["extension"] = extension
    return Element(**values)
