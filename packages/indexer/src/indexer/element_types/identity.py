"""Generation, `SourceUnitId` and `ElementId` of legacy job output (plan F-07; contract 1.1, 2.6, 3.2).

This is the single place these three identifiers are computed. The 1-A tool adapters, the 1-A security
assessment keys (group 1 I-01) and the 1-B converter (group 2 P-02) call the same functions, so a 1-A
citation or assessment record stays valid after conversion (no separate mapping table).

Generation (plan F-07 구현 결정)
    One legacy job is one generation of its document. Numbers are first given in job creation order
    (`created_at`, then `job_id`) and persisted by the document store (`assign_legacy_generations`). Recorded
    numbers never change: deleting or retrying a job does not renumber, and an unseen job (or a new
    publication generation) continues after the recorded maximum.

SourceUnitId (contract 3.2 leaves the format to the implementation)
    A deterministic digest of `document_id`, unit kind and ordinal: unique in the document and stable for
    the source file. The legacy unit of an element comes from its office location or page:
    XLSX sheet → `sheet` (order of the workbook's sheets), PPTX → `slide`, HWPX `sectionN.xml` and HWP
    section → `section` (N + 1), PDF and rendered pages → `page`. Legacy DOCX blocks and elements without
    a location record no physical unit; they belong to the single `whole_file` unit.

ElementId (contract 2.6: region + role in region + position in region)
    The legacy region is the source unit (an XLSX region also carries its cell range). The role is the
    contract element type with its text role. The position key is, in this order: the XLSX range or cell,
    the normalized bounding box (rounded to 1/1000), the HWP paragraph / DOCX block index, the PPTX shape
    container, the image asset hash, and otherwise the text digest. Sections use the parent section path and
    the title instead (2.6). Elements with the same key are told apart by their occurrence order.
    The legacy `e{n}` id and the element's list position are never used (contract 1.1, 12.2), so inserting
    or removing other elements on reprocessing keeps the id of an element whose key is unchanged.
"""
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId, ElementId, Generation, SourceUnitId
from indexer.contract.placeholders import ElementType
from indexer.contract.source_units import EvidenceKind, SourceUnitKind
from indexer.contract.values import BoundingBox, ElementRef, SourceLocation, SourceRange

LEGACY_IDENTITY_VERSION = "1"
_POSITION_DIGITS = 3
_HWPX_SECTION = re.compile(r"Contents/section(\d+)\.xml")

# --- Generation -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LegacyJob:
    """What numbering needs from a legacy job record (`artifact_store.list_jobs`)."""
    job_id: str
    created_at: str | datetime | None


def jobs_in_creation_order(jobs: Iterable[LegacyJob | Mapping[str, Any]]) -> list[str]:
    def key(job) -> tuple[str, str]:
        job_id, created = ((job.job_id, job.created_at) if isinstance(job, LegacyJob)
                           else (job["job_id"], job.get("created_at")))
        created = created.isoformat() if isinstance(created, datetime) else (created or "")
        return created, str(job_id)
    return [job_id for _, job_id in sorted(key(job) for job in jobs)]


class GenerationRegistry(Protocol):
    """`DocumentStore.assign_legacy_generations` (plan F-03 문서 메타)."""

    def assign_legacy_generations(self, document_id: DocumentId, job_ids: Sequence[str]
                                  ) -> dict[str, Generation]: ...


def legacy_generations(registry: GenerationRegistry, document_id: DocumentId,
                       jobs: Iterable[LegacyJob | Mapping[str, Any]]) -> dict[str, Generation]:
    """Job id → generation for every job ever numbered for the document (deleted jobs included)."""
    return registry.assign_legacy_generations(document_id, jobs_in_creation_order(jobs))


# --- Source units ---------------------------------------------------------------------------------------


def _digest(value: Any, length: int = 32) -> str:
    return canonical_hash(value).removeprefix("sha256:")[:length]


def source_unit_id(document_id: DocumentId, unit_kind: SourceUnitKind, ordinal: int) -> SourceUnitId:
    if type(ordinal) is not int or ordinal < 1:
        raise ValueError("source unit ordinal starts at 1 (contract 3.2)")
    return SourceUnitId("su_" + _digest({"scheme": "source_unit", "version": LEGACY_IDENTITY_VERSION,
                                          "document_id": document_id, "unit_kind": SourceUnitKind(unit_kind),
                                          "ordinal": ordinal}))


@dataclass(frozen=True)
class LegacyUnit:
    unit_kind: SourceUnitKind
    ordinal: int
    label: str | None = None

    def source_unit_id(self, document_id: DocumentId) -> SourceUnitId:
        return source_unit_id(document_id, self.unit_kind, self.ordinal)


def _office(element: Mapping[str, Any]) -> Mapping[str, Any]:
    location = element.get("office_location")
    return location if isinstance(location, Mapping) else {}


def _xlsx_region(element: Mapping[str, Any]) -> Mapping[str, Any]:
    region = element.get("xlsx_region")
    return region if isinstance(region, Mapping) else {}


def legacy_source_unit(element: Mapping[str, Any], *, sheet_names: Sequence[str] = ()) -> LegacyUnit:
    """The source unit of a normalized legacy element (`chunking.normalize_elements` output)."""
    location, region = _office(element), _xlsx_region(element)
    sheet = location.get("sheet") if str(location.get("kind", "")).startswith("xlsx_") else region.get("sheet")
    if isinstance(sheet, str):
        if sheet not in sheet_names:
            raise ValueError("the workbook's sheet order is needed to number an XLSX sheet unit")
        return LegacyUnit(SourceUnitKind.SHEET, list(sheet_names).index(sheet) + 1, sheet)
    kind = location.get("kind")
    if kind == "pptx_slide" and type(location.get("slide")) is int:
        return LegacyUnit(SourceUnitKind.SLIDE, location["slide"])
    if kind == "hwpx_section" and (match := _HWPX_SECTION.fullmatch(str(location.get("section", "")))):
        return LegacyUnit(SourceUnitKind.SECTION, int(match.group(1)) + 1)
    if kind == "hwp_paragraph" and type(location.get("section")) is int:
        return LegacyUnit(SourceUnitKind.SECTION, location["section"] + 1)
    page = element.get("page")
    if type(page) is int and page > 0:
        return LegacyUnit(SourceUnitKind.PAGE, page)
    return LegacyUnit(SourceUnitKind.WHOLE_FILE, 1)


# --- Element type, role and evidence kind ---------------------------------------------------------------

_TEXT_ROLES = {
    "paragraph": "body", "text": "body", "list": "list_item", "caption": "caption", "footnote": "footnote",
    "header": "header", "footer": "footer", "page_number": "page_number", "index": "table_of_contents",
    "code": "code",
}
_ELEMENT_TYPES = {"heading": "section", "table": "table", "chart": "chart", "figure": "figure", "image": "figure",
                  "equation": "formula", "formula": "formula"}


def legacy_element_type(element: Mapping[str, Any]) -> tuple[ElementType, str | None]:
    """Contract 2.3 element type and text role of a legacy element (`text_role` only for `text`)."""
    kind = str(element.get("kind") or "other")
    if kind in _ELEMENT_TYPES:
        return ElementType(_ELEMENT_TYPES[kind]), None
    return ElementType("text"), _TEXT_ROLES.get(kind, "other")


def legacy_evidence_kind(element: Mapping[str, Any]) -> EvidenceKind:
    """Contract 3.4 evidence kind of a legacy element (group 1 I-03 구현 결정: from `category` and `_origin`).

    Image analysis output → `image_text`, the user's image description → `image_content`, tables →
    `table_value`, charts → `chart_value`, formulas → `formula`, other figures → `image_text` (text the parser
    read in the image), body, headings, lists and captions → `body_text`.
    """
    origin = element.get("source_origin")
    if origin == "visual_analysis":
        return EvidenceKind.IMAGE_TEXT
    if origin == "visual_description":
        return EvidenceKind.IMAGE_CONTENT
    element_type, _ = legacy_element_type(element)
    return {"table": EvidenceKind.TABLE_VALUE, "chart": EvidenceKind.CHART_VALUE, "formula": EvidenceKind.FORMULA,
            "figure": EvidenceKind.IMAGE_TEXT}.get(element_type, EvidenceKind.BODY_TEXT)


# --- Locations ------------------------------------------------------------------------------------------


def _bbox(element: Mapping[str, Any]) -> BoundingBox | None:
    """Bounding box of normalized (0–1) parser coordinates; pixel coordinates are not converted."""
    points = element.get("coordinates")
    if not isinstance(points, list) or not points:
        return None
    try:
        xs = [float(point["x"]) for point in points]
        ys = [float(point["y"]) for point in points]
    except (TypeError, KeyError, ValueError):
        return None
    if element.get("coordinate_space") or not all(0 <= value <= 1 for value in (*xs, *ys)):
        return None
    return BoundingBox(x0=min(xs), y0=min(ys), x1=max(xs), y1=max(ys))


def legacy_source_location(document_id: DocumentId, element: Mapping[str, Any], *,
                           sheet_names: Sequence[str] = ()) -> SourceLocation:
    unit = legacy_source_unit(element, sheet_names=sheet_names)
    values: dict[str, Any] = {"document_id": document_id, "source_unit_id": unit.source_unit_id(document_id),
                              "unit_kind": unit.unit_kind}
    location, region = _office(element), _xlsx_region(element)
    if unit.unit_kind == SourceUnitKind.PAGE:
        values["page_number"] = unit.ordinal
        if bbox := _bbox(element):
            values["bbox"] = bbox
    elif unit.unit_kind == SourceUnitKind.SHEET:
        values["sheet_name"] = unit.label
        start = location.get("start") or location.get("cell") or region.get("start")
        end = location.get("end") or region.get("end") or start
        if isinstance(start, str):
            values["a1_range"] = start if start == end else f"{start}:{end}"
    elif unit.unit_kind == SourceUnitKind.SLIDE:
        values["slide_number"] = unit.ordinal
    elif location.get("kind") == "hwp_paragraph":
        values["paragraph_path"] = [location["section"], location["paragraph"]]
    return SourceLocation(**values)


def legacy_source_range(document_id: DocumentId, element: Mapping[str, Any], *,
                        sheet_names: Sequence[str] = ()) -> SourceRange:
    """The source range of one legacy element; the security assessment key uses it as is (group 1 I-01)."""
    location = legacy_source_location(document_id, element, sheet_names=sheet_names)
    return SourceRange(document_id=document_id, source_unit_ids=[location.source_unit_id],
                       source_locations=[location])


# --- ElementId ------------------------------------------------------------------------------------------


def _position(element: Mapping[str, Any]) -> dict[str, Any]:
    location, region = _office(element), _xlsx_region(element)
    if region.get("start"):
        return {"range": [region.get("sheet"), region["start"], region.get("end")]}
    if location.get("kind") == "xlsx_range":
        return {"range": [location.get("sheet"), location.get("start"), location.get("end")]}
    if location.get("kind") == "xlsx_cell":
        return {"cell": [location.get("sheet"), location.get("cell")]}
    if bbox := _bbox(element):
        return {"bbox": [round(value, _POSITION_DIGITS) for value in (bbox.x0, bbox.y0, bbox.x1, bbox.y1)]}
    if location.get("kind") == "hwp_paragraph":
        return {"paragraph": location.get("paragraph")}
    if location.get("kind") == "docx_block":
        return {"block": location.get("block")}
    if element.get("container_id"):
        return {"container": element["container_id"]}
    if element.get("asset_id"):
        return {"asset": element["asset_id"]}
    return {"text": canonical_hash(str(element.get("text") or ""))}


def _identity_key(element: Mapping[str, Any], sheet_names: Sequence[str]) -> dict[str, Any]:
    element_type, text_role = legacy_element_type(element)
    if element_type == "section":
        path = [str(part) for part in element.get("heading_path") or []]
        title = str(element.get("text") or "")
        parents = path[:-1] if path and path[-1] == title else path
        return {"role": [element_type, None], "section": {"parents": parents, "title": title}}
    unit = legacy_source_unit(element, sheet_names=sheet_names)
    return {"region": [unit.unit_kind, unit.ordinal], "role": [element_type, text_role],
            "position": _position(element)}


def legacy_element_ids(elements: Sequence[Mapping[str, Any]], *,
                       sheet_names: Sequence[str] = ()) -> list[ElementId]:
    """`ElementId` of each legacy element of one job, in the given order (contract 2.6).

    Needs the whole element list of the job: same-key elements are numbered by occurrence. Raises when two
    ids would collide (the document-wide uniqueness of 2.6).
    """
    seen: Counter[str] = Counter()
    ids: list[ElementId] = []
    for element in elements:
        key = canonical_hash(_identity_key(element, sheet_names))
        ids.append(ElementId("el_" + _digest({"scheme": "element", "version": LEGACY_IDENTITY_VERSION,
                                              "key": key, "occurrence": seen[key]})))
        seen[key] += 1
    if len(set(ids)) != len(ids):
        raise ValueError("element identifiers collide in the document")
    return ids


def legacy_element_refs(document_id: DocumentId, generation: Generation, elements: Sequence[Mapping[str, Any]],
                        *, sheet_names: Sequence[str] = ()) -> list[ElementRef]:
    """Contract 1.2 `ElementRef` of each legacy element of the job numbered `generation`."""
    ids = legacy_element_ids(elements, sheet_names=sheet_names)
    return [ElementRef(document_id=document_id, generation=generation, element_id=element_id,
                       element_type=legacy_element_type(element)[0])
            for element_id, element in zip(ids, elements, strict=True)]
