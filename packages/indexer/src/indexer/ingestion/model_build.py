"""Model construction for a new upload: parser output → source units, regions and candidates → elements through
the type bundles → structural relations, `EvidenceCoverage` and `DocumentOverview` of one generation.

Steps (plan P-02 applied to new uploads)
1. `parser_output.read_blocks`: blocks placed on the complete source unit list (3.2).
2. Section hierarchy (`element_types.headings`, PoC heading rules) and structural links between nearby blocks
   (caption and table continuation rules of the PoC `structure_relations`), both conservative.
3. One region per parser block (3.5): `region_key` from the source unit and the block position (normalized box,
   structural location, image hash or text digest). Its status is the first-pass outcome below.
4. One candidate per region (3.7) in the schema of the element type's bundle; `identify` keys of all candidates
   → `identity.element_ids` (document-wide, deterministic: the same parser output gives the same ids).
5. `build_elements` with the resolved parent section, reading order, caption link, provenance and quality.

First-pass region outcome (implementation decision, contract 3.5, plan C-2): no validator runs in this step.
- Native extraction (`Origin.source`): the content is the source structure itself → `accepted`; properties the
  bundle inferred (axes, table kind, levels from markers) stay unverified.
- Layout parser / VLM output: the primary route's result is adopted with no fallback attempted and nothing
  verified → `degraded` (element quality `degraded`: usable with a trust marker), every property unverified.
- Parser blocks the image policy suppressed → `excluded` (no element).
- Placeholders for content a parser has to read when none could be used (`Block.deferred`: a page without a text
  layer, the images of a page) → `deferred` (1.10 rule 4; no element, the coverage reports the gap).
- Content a parser was asked to read and could not (`Block.failed`: an image, or the layout of a page whose text
  layer was kept) → `failed` (no element, the coverage reports the gap).
A validating route later moves regions to `accepted` through reprocessing (3.5 transitions).
"""
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from itertools import pairwise

from indexer.contract.base import canonical_hash
from indexer.contract.capabilities import (
    CapabilityRevision,
    CapabilityState,
    DocumentCapabilities,
    Operation,
    OperationState,
    SearchChannel,
    SearchChannelState,
    SourceUnitCount,
)
from indexer.contract.common import AttemptId, DocumentId, ElementId, Generation, RegionId, SourceUnitId
from indexer.contract.documents import Validity
from indexer.contract.enums import (
    ContentType,
    ElementType,
    FigureClass,
    RegionStatus,
    RelationLayer,
    RelationType,
    RouteId,
    TextRole,
)
from indexer.contract.ingestion import ProcessingPhase
from indexer.contract.model import (
    DocumentOverview,
    Element,
    ModelVersion,
    Relation,
    RelationEndpoint,
)
from indexer.contract.publication import ElementLineage, LineageMapping
from indexer.contract.regions import REGION_QUALITY, Candidate, EvidenceCoverage, Region, SourceUnit
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import (
    Completeness,
    CoverageGapReason,
    ElementPurpose,
    Origin,
    Provenance,
    QualityStatus,
    SourceLocation,
    SourceRange,
)
from indexer.element_types import MODEL_CORE_VERSION, BuildContext, BundleRegistry, default_registry
from indexer.element_types.bundle import Properties, element_ref
from indexer.element_types.headings import number_label, resolve_hierarchy
from indexer.element_types.html_content import column_headers, first_table, grid_cells, header_signature
from indexer.element_types.identity import element_ids, source_unit_id
from indexer.ingestion.formats import LOCAL_FORMATS, NATIVE_FORMATS
from indexer.ingestion.parser_output import PAGE_FORMATS, Block, ParserOutput, UnitSpec, read_blocks

TEXT_ROLES = {"paragraph": TextRole.BODY, "text": TextRole.BODY, "list": TextRole.LIST_ITEM,
              "caption": TextRole.CAPTION, "footnote": TextRole.FOOTNOTE, "header": TextRole.HEADER,
              "page_header": TextRole.HEADER, "footer": TextRole.FOOTER, "page_footer": TextRole.FOOTER,
              "page_number": TextRole.PAGE_NUMBER, "index": TextRole.TABLE_OF_CONTENTS, "code": TextRole.CODE}
FIGURE_KINDS = {"figure", "chart", "image"}
FURNITURE = {"caption", "header", "footer", "page_header", "page_footer", "page_number"}
# Evidence a parser category signals beyond what the element's bundle extracts (left for later routes).
SUBTYPE_EVIDENCE = {"chart": EvidenceKind.CHART_VALUE, "equation": EvidenceKind.FORMULA}
# Evidence kinds the route that read a unit detects over the whole unit; others need classifiers not run yet.
DETECTED_KINDS = {
    RouteId.LAYOUT_ANALYSIS: {EvidenceKind.BODY_TEXT, EvidenceKind.TABLE_VALUE, EvidenceKind.TABLE_STRUCTURE,
                              EvidenceKind.IMAGE_TEXT},
    RouteId.NATIVE_EXTRACTION: {EvidenceKind.BODY_TEXT, EvidenceKind.TABLE_VALUE, EvidenceKind.TABLE_STRUCTURE},
    RouteId.FORMAT_CONVERSION: {EvidenceKind.BODY_TEXT, EvidenceKind.TABLE_VALUE, EvidenceKind.TABLE_STRUCTURE},
}
SOURCE_ROUTES = frozenset({RouteId.NATIVE_EXTRACTION, RouteId.FORMAT_CONVERSION})  # read from the source itself
# What must have been produced (and verified) for each evidence kind of a region; other unverified properties
# are reported in `EvidenceCoverage.unverified_properties`.
REQUIRED_PROPERTIES = {EvidenceKind.BODY_TEXT: ("text",), EvidenceKind.TABLE_VALUE: ("cell_values",),
                       EvidenceKind.TABLE_STRUCTURE: ("grid",), EvidenceKind.IMAGE_TEXT: ("ocr_text",),
                       EvidenceKind.IMAGE_CONTENT: ("description",), EvidenceKind.FORM_VALUE: ("fields",)}
STATUS_GAP = {RegionStatus.DEGRADED: CoverageGapReason.DEGRADED_PROPERTY, RegionStatus.FAILED: CoverageGapReason.FAILED,
              RegionStatus.DEFERRED: CoverageGapReason.DEFERRED}
TABLE_CAPTION = re.compile(r"^[<\[(]?\s*(?:표|table)(?=\s|\d|[.:])", re.IGNORECASE)
FIGURE_CAPTION = re.compile(r"^[<\[(]?\s*(?:그림|도표|차트|figure|chart)(?=\s|\d|[.:])", re.IGNORECASE)
CONTINUED = re.compile(r"(?:계속|이어짐|continued)", re.IGNORECASE)
TABLE_NUMBER = re.compile(r"^(?:표|table)\s*\d+(?:[.-]\d+)*", re.IGNORECASE)
# a note marker: ending a cell's text (`120*`, `매출액주1)`), or opening a footnote (`* 잠정치`, `주1) ...`)
# (a numbered mark `1)` right after a digit, `.` or `(` is part of the value: `(2021)`, `(1)`, `(12.5)`)
_MARK = r"(?:\*+|†+|‡+|주\s*\d+\)|(?<![(\d.])\d{1,2}\))"
CELL_MARK = re.compile(_MARK + r"$")
NOTE_MARK = re.compile(r"^\s*(" + _MARK + r")")


@dataclass(frozen=True)
class BuildOptions:
    generation: Generation
    attempt_id: AttemptId
    title: str | None = None  # document metadata title; else the first section title
    phase: ProcessingPhase = ProcessingPhase.EXTRACTING
    validity: Validity = Validity.EFFECTIVE  # the document's values (2.4); extract passes them
    effective_date: date | None = None
    image_object_key: Callable[[str], str] | None = None  # asset id → stored image key (figure extension)


@dataclass(frozen=True)
class ModelBuild:
    source_units: list[SourceUnit]
    regions: list[Region]
    candidates: list[Candidate]
    elements: list[Element]
    relations: list[Relation]
    evidence_coverage: dict[SourceUnitId, list[EvidenceCoverage]]
    overview: DocumentOverview
    model_version: ModelVersion
    # Regions of individual pictures and of what was read in them (`Block.picture`): the quality gate's ratio leaves
    # them out (`ingestion.quality`).
    picture_regions: frozenset[RegionId] = frozenset()
    # Regions of labels that name the structure (`Block.structural`): not evidence, not extracted content.
    structural_regions: frozenset[RegionId] = frozenset()
    # The provider that read an element, for the elements a parser read (`Block.reader`).
    readers: dict[ElementId, str] = field(default_factory=dict)
    unsupported_regions: frozenset[RegionId] = frozenset()  # left unread for want of a reading (`Block.unsupported`)
    # The parser element (`ParserOutput.elements` index) each element was built from (3.16 review).
    raw_of: dict[ElementId, int] = field(default_factory=dict)


def _digest(value) -> str:
    return canonical_hash(value).removeprefix("sha256:")[:32]


def _element_type(block: Block) -> ElementType:
    if block.kind == "heading":
        return ElementType.SECTION
    if block.kind == "table":
        return ElementType.TABLE
    if block.kind in FIGURE_KINDS:
        return ElementType.FIGURE
    return ElementType.TEXT


def _content_type(block: Block) -> ContentType:
    return {"table": ContentType.TABLE, "equation": ContentType.FORMULA}.get(
        block.kind, ContentType.FIGURE if block.kind in FIGURE_KINDS else ContentType.TEXT)


def _has_content(block: Block) -> bool:
    return bool(block.text.strip() or block.asset_id or block.kind in FIGURE_KINDS
                or (block.kind == "table" and first_table(block.html) is not None))


# --- Document-level structure ------------------------------------------------------------------------------


def _hierarchy(blocks: list[Block], output: ParserOutput) -> dict[int, dict]:
    items = []
    for block in blocks:
        item = {"kind": block.kind if block.kind != "heading" or block.text else "other", "text": block.text,
                "key": block.index, "page": block.page_number,
                "top": block.bbox.y0 if block.bbox else None, "bottom": block.bbox.y1 if block.bbox else None}
        if item["kind"] == "heading":
            item.update(heading_level=block.heading_level or 1, heading_level_origin=block.heading_level_origin,
                        heading_level_explicit=block.heading_explicit, parser_label=block.parser_label)
        items.append(item)
    resolve_hierarchy(items, page_headers_may_be_chapters=output.format in PAGE_FORMATS)
    for block, item in zip(blocks, items, strict=True):
        if item["kind"] == "heading" and block.kind != "heading":  # promoted chapter page header
            block.kind = "heading"
        if item["kind"] != "heading" and block.kind == "heading":  # empty heading text
            block.kind = "other"
        if block.kind == "heading":
            block.heading_level, block.heading_level_origin = item["heading_level"], item["heading_level_origin"]
    return {item["key"]: item for item in items}


def _table_caption(block: Block) -> str:
    table = first_table(block.html)
    caption = table.find("caption") if table is not None else None
    return caption.get_text(" ", strip=True) if caption is not None else ""


def _links(blocks: list[Block], items: Mapping[int, dict]) -> tuple[dict[int, int], dict[int, int]]:
    """({table/figure index: caption block index}, {table index: continued table index}) — PoC
    `structure_relations.table_relationships`/`figure_relationships` rules on blocks of the same unit."""
    captions: dict[int, int] = {}
    continues: dict[int, int] = {}
    tables: list[tuple[int, list, str]] = []
    for position, block in enumerate(blocks):
        near = [blocks[i] for i in (position - 1, position + 1) if 0 <= i < len(blocks)]
        if block.kind == "table":
            table = first_table(block.html)
            if table is None or table.find("table") is not None:
                continue
            caption = _table_caption(block)
            if not caption:
                found = [other for other in near if other.kind == "caption" and other.unit == block.unit
                         and TABLE_CAPTION.match(other.text)]
                others = [blocks[i] for i in (position - 2, position + 2) if 0 <= i < len(blocks)
                          and blocks[i].kind == "table" and blocks[i].unit == block.unit]
                if len(found) == 1 and not others:
                    captions[block.index], caption = found[0].index, found[0].text
            cells = grid_cells(table)
            if cells:
                tables.append((position, cells, caption))
        elif block.kind in FIGURE_KINDS:
            found = [(i, blocks[i]) for i in (position - 1, position + 1) if 0 <= i < len(blocks)
                     and blocks[i].kind == "caption" and blocks[i].unit == block.unit
                     and FIGURE_CAPTION.match(blocks[i].text)]
            if len(found) != 1:
                continue
            caption_position, caption = found[0]
            other = 2 * caption_position - position
            if 0 <= other < len(blocks) and blocks[other].unit == block.unit and blocks[other].kind in FIGURE_KINDS:
                continue
            captions[block.index] = caption.index
    for (left, left_cells, left_caption), (right, right_cells, right_caption) in pairwise(tables):
        previous, current = blocks[left], blocks[right]
        if (previous.page_number is None or current.page_number != previous.page_number + 1
                or items[previous.index]["heading_path"] != items[current.index]["heading_path"]
                or not CONTINUED.search(right_caption)
                or any(block.kind not in FURNITURE for block in blocks[left + 1:right])):
            continue
        old_number, new_number = TABLE_NUMBER.match(left_caption.strip()), TABLE_NUMBER.match(right_caption.strip())
        if not old_number or not new_number or (old_number.group().casefold().replace(" ", "")
                                                != new_number.group().casefold().replace(" ", "")):
            continue
        old_width = max(cell.column + cell.columns for cell in left_cells)
        new_width = max(cell.column + cell.columns for cell in right_cells)
        old_headers, new_headers = column_headers(left_cells), column_headers(right_cells)
        if old_width != new_width or not old_headers or (
                new_headers and header_signature(new_headers) != header_signature(old_headers)):
            continue
        continues[current.index] = previous.index
    return captions, continues


def _page_ranges(blocks: list[Block]) -> dict[int, dict]:
    ranges = {}
    for position, block in enumerate(blocks):
        if block.kind != "heading" or block.page_number is None:
            continue
        end = block.page_number
        for later in blocks[position + 1:]:
            if later.kind == "heading" and (later.heading_level or 1) <= (block.heading_level or 1):
                break
            if later.page_number is None:
                end = None
                break
            end = max(end, later.page_number)
        if end is not None:
            ranges[block.index] = {"start": block.page_number, "end": end}
    return ranges


# --- Regions and candidates --------------------------------------------------------------------------------


def _candidate_data(block: Block, item: dict, page_range: dict | None, page_split: bool,
                    options: BuildOptions) -> dict:
    element_type = _element_type(block)
    if element_type == ElementType.SECTION:
        data = {"title": block.text, "level": block.heading_level or 1,
                "level_origin": block.heading_level_origin or "parser", "parents": list(item["heading_path"][:-1])}
        if label := number_label(block.text):
            data["number_label"] = label
        if page_range:
            data["page_range"] = page_range
        return data
    if element_type == ElementType.TABLE:
        return {"html": block.html, "text": block.text, **({"page_split": True} if page_split else {})}
    if element_type == ElementType.FIGURE:
        data = {"text": block.text}
        if block.asset_id and options.image_object_key is not None:
            data["image_object_key"] = options.image_object_key(block.asset_id)
        return data
    return {"text": block.text, "text_role": TEXT_ROLES.get(block.kind, TextRole.OTHER)}


def _region(block: Block, output: ParserOutput, unit_id: SourceUnitId, key: str, region_id: RegionId,
            properties: Properties, evidence: list[EvidenceKind], options: BuildOptions) -> Region:
    if block.excluded:
        status, verified, unverified = RegionStatus.EXCLUDED, [], []
    elif block.deferred:
        status, verified, unverified = RegionStatus.DEFERRED, [], []
    elif block.failed:
        status, verified, unverified = RegionStatus.FAILED, [], []
    elif block.origin == Origin.SOURCE:
        status = RegionStatus.ACCEPTED
        verified = [name for name in properties.produced if name not in properties.inferred]
        unverified = list(properties.inferred)
    else:
        status, verified, unverified = RegionStatus.DEGRADED, [], list(properties.produced)
    content_type = _content_type(block)
    values = {"region_id": region_id, "document_id": output.document_id, "source_unit_id": unit_id,
              "region_key": key, "source_layer": block.unit.source_layer, "content_type": content_type,
              "content_subtype": block.kind, "classification_confidence": None, "status": status,
              "verified_properties": verified, "unverified_properties": unverified, "evidence_kinds": evidence,
              "input_hash": block.input_hash, "attempt_ids": [options.attempt_id]}
    if block.bbox is not None:
        values["bbox"] = block.bbox
    if content_type == ContentType.FIGURE and block.kind == "chart":
        values["figure_class"] = FigureClass.CHART  # the parser's layout label; values are not extracted
    return Region(**values)


def _location(block: Block, output: ParserOutput, unit_id: SourceUnitId) -> SourceLocation:
    values = {"document_id": output.document_id, "source_unit_id": unit_id, "unit_kind": block.unit.unit_kind}
    for name in ("page_number", "bbox", "sheet_name", "a1_range", "slide_number", "paragraph_path"):
        if getattr(block, name) is not None:
            values[name] = getattr(block, name)
    return SourceLocation(**values)


# --- Coverage and overview ---------------------------------------------------------------------------------


def _completeness(ok: int, total: int, reasons: set[CoverageGapReason], ranges: list) -> Completeness:
    if ok == total:
        return Completeness(state="complete", reasons=[])
    ordered = [reason for reason in CoverageGapReason if reason in reasons] or [CoverageGapReason.UNKNOWN]
    return Completeness(state="partial" if ok else "unknown", reasons=ordered, unconfirmed_ranges=ranges)


def region_identity(unit_id: SourceUnitId, position: Mapping, occurrence: int) -> tuple[str, RegionId]:
    """The key and id of a region: its unit, its place and which of the blocks at that place it is."""
    identity = {"unit": unit_id, "position": position}
    region_key = "rk_" + _digest({**identity, **({"occurrence": occurrence} if occurrence else {})})
    return region_key, RegionId("rg_" + _digest({"region_key": region_key}))


def _read_incompletely(item: EvidenceCoverage, whole: list[SourceRange]) -> EvidenceCoverage:
    """The coverage of a kind on a page whose reading did not hold all its text (`ParserOutput.incomplete_pages`):
    what was found stays, but nothing is complete — absent from an incomplete reading is not absent from the page.
    A kind the file cannot hold at all stays `no`."""
    if item.may_contain == "no":
        return item
    state = "partial" if item.may_contain == "yes" else "unknown"
    gap = Completeness(state=state, reasons=[CoverageGapReason.METHOD_INCOMPLETE], unconfirmed_ranges=whole)
    return item.model_copy(update={
        "extracted": gap if item.extracted.state == "complete" else item.extracted,
        "validated": gap if item.validated.state == "complete" else item.validated})


def _unit_coverage(output: ParserOutput, spec: UnitSpec, unit_id: SourceUnitId, regions: list[Region],
                   kinds: list[EvidenceKind], route: RouteId, pictured: bool, generation: Generation,
                   kind_properties: Mapping[EvidenceKind, set[str]]) -> list[EvidenceCoverage]:
    whole = [SourceRange(document_id=output.document_id, source_unit_ids=[unit_id])]
    result = []
    page_failed = spec.unit_kind.value == "page" and spec.ordinal in output.failed_pages
    for kind in kinds:
        base = {"generation": generation, "evidence_kind": kind, "indexed": []}
        if page_failed:
            gap = Completeness(state="unknown", reasons=[CoverageGapReason.FAILED], unconfirmed_ranges=whole)
            result.append(EvidenceCoverage(**base, may_contain="unknown", extracted=gap, validated=gap,
                                           unverified_properties=[]))
            continue
        holders = [region for region in regions if kind in region.evidence_kinds
                   and region.status != RegionStatus.EXCLUDED]
        if not holders and str(kind) in output.absent_kinds:  # the file has no part that could hold it
            done = Completeness(state="complete", reasons=[])
            result.append(EvidenceCoverage(**base, may_contain="no", extracted=done, validated=done,
                                           unverified_properties=[]))
            continue
        if not holders:
            detected = kind in DETECTED_KINDS.get(route, set())
            extracted = (Completeness(state="complete", reasons=[]) if detected else
                         Completeness(state="unknown", reasons=[CoverageGapReason.NOT_CLASSIFIED],
                                      unconfirmed_ranges=whole))
            # A kind not found is absent (1.5) only where it was looked for: a source read by its structure, or a
            # page a layout parser read whole. A PDF no parser or OCR was called for keeps its earlier answer; one
            # whose pictures alone were sent (`pictured`), whatever came of it, was not looked at. A failed,
            # deferred or incompletely read part keeps its own gap.
            looked = (output.format in LOCAL_FORMATS or spec.ordinal in output.layout_pages
                      or (route in SOURCE_ROUTES and not pictured))
            validated = (extracted if looked or not detected else
                         Completeness(state="unknown", reasons=[CoverageGapReason.UNPROCESSED],
                                      unconfirmed_ranges=whole))
            result.append(EvidenceCoverage(**base, may_contain="unknown", extracted=extracted, validated=validated,
                                           unverified_properties=[]))
            continue
        required = REQUIRED_PROPERTIES.get(kind)
        extracted_ok, validated_ok, unverified = [], [], set()
        extract_gaps, validate_gaps = set(), set()
        for region in holders:
            produced = set(region.verified_properties) | set(region.unverified_properties)
            unverified |= set(region.unverified_properties) & kind_properties.get(kind, set())
            if required and set(required) <= produced:
                extracted_ok.append(region)
            else:
                extract_gaps.add(STATUS_GAP[region.status]
                                 if region.status in (RegionStatus.FAILED, RegionStatus.DEFERRED)
                                 else CoverageGapReason.DEFERRED)
            if required and set(required) <= set(region.verified_properties):
                validated_ok.append(region)
            else:
                validate_gaps.add(STATUS_GAP.get(region.status, CoverageGapReason.UNPROCESSED))

        def ranges(done: list[Region], holders: list[Region] = holders) -> list[SourceRange]:
            missing = [region.region_id for region in holders if region not in done]
            return [SourceRange(document_id=output.document_id, source_unit_ids=[unit_id], region_ids=missing)]

        result.append(EvidenceCoverage(
            **base, may_contain="yes",
            extracted=_completeness(len(extracted_ok), len(holders), extract_gaps, ranges(extracted_ok)),
            validated=_completeness(len(validated_ok), len(holders), validate_gaps, ranges(validated_ok)),
            unverified_properties=sorted(unverified)))
    if spec.unit_kind.value == "page" and spec.ordinal in output.incomplete_pages:
        result = [_read_incompletely(item, whole) for item in result]
    return result


def _combine(states: list[OperationState]) -> OperationState:
    for state in (CapabilityState.AVAILABLE, CapabilityState.LIMITED, CapabilityState.UNAVAILABLE):
        matching = [item for item in states if item.state == state]
        if matching:
            limitations = sorted({text for item in matching for text in item.limitations})
            return OperationState(state=state, limitations=limitations if state == CapabilityState.LIMITED else [])
    return OperationState(state=CapabilityState.UNSUPPORTED, limitations=[])


def _capabilities(output: ParserOutput, options: BuildOptions, elements: list[Element], relations: list[Relation],
                  units: list[SourceUnit], registry: BundleRegistry) -> DocumentCapabilities:
    counts: dict[ElementType, Counter] = {}
    traits: Counter = Counter()
    per_operation: dict[Operation, list[OperationState]] = {operation: [] for operation in Operation}
    for element in elements:
        counts.setdefault(element.element_type, Counter())[element.quality_status] += 1
        bundle = registry[element.element_type]
        for operation, state in bundle.capabilities(element).operations.items():
            per_operation[operation].append(state)
        if element.element_type == ElementType.TABLE and (table := bundle.extension(element)) is not None:
            traits.update(table.traits)
    index_pending = "index_pending"
    return DocumentCapabilities(
        generation=options.generation, phase=options.phase,
        search_channels=[SearchChannelState(channel=channel, state=CapabilityState.UNAVAILABLE,
                                            reason=index_pending)
                         for channel in (SearchChannel.LEXICAL, SearchChannel.EXACT_MATCH)],
        representation_kinds=[], exact_match_supported=False,
        element_counts={element_type: {QualityStatus(status): count for status, count in counter.items()}
                        for element_type, counter in counts.items()},
        table_trait_counts=dict(traits),
        operations={operation: _combine(states) for operation, states in per_operation.items()},
        relation_layers=[RelationLayer.STRUCTURAL] if relations else [],
        revision=CapabilityRevision(validity=options.validity, effective_date=options.effective_date),
        source_units=[SourceUnitCount(unit_kind=kind, count=count) for kind, count in
                      Counter(unit.unit_kind for unit in units).items()],
        child_documents=[])


# --- Build ---------------------------------------------------------------------------------------------------


def build_model(output: ParserOutput, options: BuildOptions, registry: BundleRegistry | None = None) -> ModelBuild:
    registry = registry or default_registry()
    specs, all_blocks = read_blocks(output)
    unit_ids = {spec: source_unit_id(output.document_id, spec.unit_kind, spec.ordinal) for spec in specs}
    blocks = [block for block in all_blocks if _has_content(block)]
    items = _hierarchy(blocks, output)
    kept = [block for block in blocks if not block.unread and not block.notice]  # what captions and notes link
    captions, continues = _links(kept, items)
    footnotes = _footnotes(kept)
    split = set(continues) | set(continues.values())
    page_ranges = _page_ranges(blocks)

    keys_seen: Counter = Counter()
    regions: dict[int, Region] = {}
    candidates: dict[int, Candidate] = {}
    for block in blocks:
        unit_id = unit_ids[block.unit]
        identity = {"unit": unit_id, "position": block.position}
        occurrence = keys_seen[canonical_hash(identity)]
        keys_seen[canonical_hash(identity)] += 1
        region_key, region_id = region_identity(unit_id, block.position, occurrence)
        element_type = _element_type(block)
        bundle = registry[element_type]
        data = _candidate_data(block, items[block.index], page_ranges.get(block.index), block.index in split,
                               options)
        candidate = Candidate(candidate_id=f"{region_id}:0", region_id=region_id, attempt_id=options.attempt_id,
                              element_type=element_type, schema=bundle.candidate_schema, data=data,
                              **({"source_text": block.text} if block.text else {}))
        evidence = list(bundle.evidence_kinds())
        if (extra := SUBTYPE_EVIDENCE.get(block.kind)) and extra not in evidence:
            evidence.append(extra)
        if "page" in (block.deferred, block.failed):  # anything the layout route reads on a page may be there
            evidence += [kind for kind in EvidenceKind if kind in DETECTED_KINDS[RouteId.LAYOUT_ANALYSIS]
                         and kind not in evidence]
        # A source read by its structure shows its own tables, not one drawn in a picture nothing looked at.
        if output.format in NATIVE_FORMATS and block.unsearched:
            evidence += [kind for kind in (EvidenceKind.TABLE_VALUE, EvidenceKind.TABLE_STRUCTURE)
                         if kind not in evidence]
        if block.notice:  # the system's words hold nothing
            evidence = []
        elif block.unread_kinds:  # what is not read holds what the source says it is
            evidence = [EvidenceKind(kind) for kind in block.unread_kinds]
        regions[block.index] = _region(block, output, unit_id, region_key, region_id, bundle.properties(candidate),
                                       evidence, options)
        if not block.unread:
            candidates[block.index] = candidate

    built = [block for block in blocks if block.index in candidates]
    keys = [(block, registry[candidates[block.index].element_type].identify(candidates[block.index],
                                                                            regions[block.index]))
            for block in built]
    ids = element_ids([key for _, block_keys in keys for key in block_keys])
    ids_by_block: dict[int, tuple[ElementId, ...]] = {}
    cursor = 0
    for block, block_keys in keys:
        ids_by_block[block.index] = tuple(ids[cursor:cursor + len(block_keys)])
        cursor += len(block_keys)

    elements: list[Element] = []
    by_block: dict[int, Element] = {}
    order: Counter = Counter()
    for block in built:
        item = items[block.index]
        enclosing = [key for key in item["heading_keys"] if key in ids_by_block]
        if block.kind == "heading":
            enclosing = [key for key in enclosing if key != block.index]
        parent = ids_by_block[enclosing[-1]][0] if enclosing else None
        region = regions[block.index]
        related = {"caption": ids_by_block[captions[block.index]][0]} if captions.get(block.index) in ids_by_block \
            else {}
        context = BuildContext(
            document_id=output.document_id, generation=options.generation, element_ids=ids_by_block[block.index],
            parent_element_id=parent, order=order[parent], source_locations=(_location(block, output,
                                                                                       region.source_unit_id),),
            provenance=Provenance(origin=block.origin, route=block.route, attempt_id=options.attempt_id,
                                  converted=True if output.converted else None, confidence=None),
            quality_status=REGION_QUALITY[region.status], related=related)
        order[parent] += 1
        produced = registry[candidates[block.index].element_type].build_elements(candidates[block.index], region,
                                                                                 context)
        if block.notice:
            produced = [element.model_copy(update={"purpose": ElementPurpose.NOTICE}) for element in produced]
        produced = [element.model_copy(update={
            "paragraph_bounds": block.paragraph_bounds})
                    if element.element_type == ElementType.TEXT else element for element in produced]
        elements.extend(produced)
        by_block[block.index] = produced[0]

    relations = _relations(output, options, by_block, captions, continues, footnotes)
    source_route = RouteId.FORMAT_CONVERSION if output.converted else RouteId.NATIVE_EXTRACTION
    # a table whose grid a model worked out from the text layer (`TABLE_GEOMETRY`) is still the local reading
    route = (source_route if all_blocks and all(
        block.origin == Origin.SOURCE or block.route == RouteId.TABLE_GEOMETRY
        for block in all_blocks if not block.deferred)
             else RouteId.LAYOUT_ANALYSIS)
    kinds_seen = set(registry.evidence_kinds()) | {kind for region in regions.values() for kind in region.evidence_kinds}
    kinds = [kind for kind in EvidenceKind if kind in kinds_seen]
    kind_properties: dict[EvidenceKind, set[str]] = {}
    for element_type in registry.element_types():
        for kind, names in registry[element_type].evidence_properties.items():
            kind_properties.setdefault(kind, set()).update(names)
    region_list = [regions[block.index] for block in blocks]
    coverage: dict[SourceUnitId, list[EvidenceCoverage]] = {}
    units: list[SourceUnit] = []
    for spec in specs:
        unit_id = unit_ids[spec]
        unit_regions = [region for region in region_list if region.source_unit_id == unit_id]
        pictured = any(block.picture and block.unit == spec for block in all_blocks)
        coverage[unit_id] = _unit_coverage(output, spec, unit_id, unit_regions, kinds, route, pictured,
                                           options.generation, kind_properties)
        units.append(SourceUnit(source_unit_id=unit_id, document_id=output.document_id, unit_kind=spec.unit_kind,
                                ordinal=spec.ordinal, source_layer=spec.source_layer,
                                classification_state="not_classified", evidence_coverage=coverage[unit_id],
                                **({"label": spec.label} if spec.label else {})))
    sections = [element for element in elements if element.element_type == ElementType.SECTION]
    titles = [element.text for element in sections if element.purpose == ElementPurpose.CONTENT]
    overview = DocumentOverview(
        document_id=output.document_id, generation=options.generation,
        title=options.title or (titles[0] if titles else None), issuer=None, semantic_type=None,
        document_date=None, outline=[element.element_id for element in sections if element.parent_element_id is None],
        summary=None, capabilities=_capabilities(output, options, elements, relations, units, registry))
    present = {element.element_type for element in elements if element.extension is not None}
    model_version = ModelVersion(core=MODEL_CORE_VERSION, extensions={
        element_type: version for element_type, version in registry.extension_versions().items()
        if element_type in present})
    return ModelBuild(units, region_list, [candidates[block.index] for block in built], elements, relations,
                      coverage, overview, model_version,
                      frozenset(regions[block.index].region_id for block in blocks if block.picture),
                      frozenset(regions[block.index].region_id for block in blocks if block.structural),
                      {by_block[block.index].element_id: block.reader for block in built if block.reader},
                      frozenset(regions[block.index].region_id for block in blocks if block.unsupported),
                      {element_id: block.index for block in built for element_id in ids_by_block[block.index]})


def replace_elements(build: ModelBuild, output: ParserOutput, options: BuildOptions, elements: list[Element],
                     registry: BundleRegistry | None = None) -> ModelBuild:
    """The build with some elements replaced (same ids), its overview capabilities recomputed (dataset tables)."""
    registry = registry or default_registry()
    overview = build.overview.model_copy(update={"capabilities": _capabilities(
        output, options, elements, build.relations, build.source_units, registry)})
    return ModelBuild(build.source_units, build.regions, build.candidates, elements, build.relations,
                      build.evidence_coverage, overview, build.model_version, build.picture_regions,
                      build.structural_regions, build.readers, build.unsupported_regions, build.raw_of)


def _mark(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _cell_mark(text: str) -> str | None:
    """The note mark ending a cell's text; a closing `)` that pairs an opening one closes the value (`(A1)`,
    `(주1)` are values or labels, `(1,234)` a negative), not a mark."""
    text = text.strip()
    found = CELL_MARK.search(text)
    if found is None or (found.group(0).endswith(")") and text.count("(") >= text.count(")")):
        return None
    return _mark(found.group(0))


def _footnotes(blocks: list[Block]) -> dict[int, int]:
    """{footnote block index: table block index}: the footnotes (parser category `footnote`) of a table, by
    structure only. The footnote blocks right after a table in its unit are its notes; a footnote elsewhere in the
    unit is a table's when it opens with a marker (`*`, `주1)`, `1)`) that ends a cell of exactly one table of the
    unit. Any other footnote stays unlinked (reference context of the tables of its unit)."""
    links: dict[int, int] = {}
    marks: dict[int, set[str]] = {}
    for position, block in enumerate(blocks):
        if block.kind != "table":
            continue
        table = first_table(block.html)
        marks[position] = {mark for cell in (grid_cells(table) if table is not None else [])
                           for mark in [_cell_mark(cell.text)] if mark}
        following = position + 1
        while following < len(blocks) and blocks[following].unit == block.unit and (
                blocks[following].kind == "footnote" or blocks[following].kind in FURNITURE - {"caption"}):
            if blocks[following].kind == "footnote":
                links[blocks[following].index] = block.index
            following += 1
    for block in blocks:
        if block.kind != "footnote" or block.index in links:
            continue
        opening = NOTE_MARK.match(block.text)
        if not opening:
            continue
        owners = [position for position in marks if blocks[position].unit == block.unit
                  and _mark(opening.group(1)) in marks[position]]
        if len(owners) == 1:
            links[block.index] = blocks[owners[0]].index
    return links


def _relations(output: ParserOutput, options: BuildOptions, by_block: Mapping[int, Element],
               captions: Mapping[int, int], continues: Mapping[int, int],
               footnotes: Mapping[int, int] | None = None) -> list[Relation]:
    relations = []
    provenance = Provenance(origin=Origin.INFERRED, attempt_id=options.attempt_id, confidence=None,
                            converted=output.converted or None)
    pairs = [(RelationType.CAPTION_OF, captions[target], target) for target in captions] + [
        (RelationType.CONTINUES, source, continues[source]) for source in continues] + [
        (RelationType.FOOTNOTE_OF, source, target) for source, target in (footnotes or {}).items()]
    for relation_type, source_block, target_block in pairs:
        if source_block not in by_block or target_block not in by_block:
            continue
        source, target = by_block[source_block], by_block[target_block]
        relations.append(Relation(
            relation_id="rel_" + _digest({"type": relation_type, "source": source.element_id,
                                          "target": target.element_id}),
            document_id=output.document_id, generation=options.generation, relation_type=relation_type,
            layer=RelationLayer.STRUCTURAL, source=RelationEndpoint(element_ref=element_ref(source)),
            target=RelationEndpoint(element_ref=element_ref(target)), provenance=provenance,
            evidence_locations=[*source.source_locations, *target.source_locations], usable_as_evidence=True))
    return relations


def lineage_between(document_id: DocumentId, from_generation: Generation, from_ids: Sequence[ElementId],
                    to_generation: Generation, to_ids: Sequence[ElementId]) -> ElementLineage:
    """4.3 lineage by identity: an id in both generations is `same`; others are `removed`/`added` (splits and
    merges need a bundle judgment that is not made here, plan P-05 step 2)."""
    before, after = set(from_ids), set(to_ids)
    mappings = [LineageMapping(kind="same", from_element_ids=[element_id], to_element_ids=[element_id])
                for element_id in sorted(before & after)]
    mappings += [LineageMapping(kind="removed", from_element_ids=[element_id], to_element_ids=[])
                 for element_id in sorted(before - after)]
    mappings += [LineageMapping(kind="added", from_element_ids=[], to_element_ids=[element_id])
                 for element_id in sorted(after - before)]
    return ElementLineage(document_id=document_id, from_generation=from_generation, to_generation=to_generation,
                          mappings=mappings)
