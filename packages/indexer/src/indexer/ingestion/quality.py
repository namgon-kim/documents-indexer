"""Minimal basic-publication quality gate (group 1 I-09 step 4; contract 3.1 `held_for_review`,
`quality_warnings`).

Measured from the built model of the first pass:
- missing source units: units whose content could not be extracted at all (failed pages);
- failed regions: regions the route could not process, over the regions with content. The regions of individual
  pictures (`ModelBuild.picture_regions`) are left out of both counts when the document has other content: a
  picture's reading adds to the document, so how many pictures were read must not change the body's failure rate;
  their gaps stay in the coverage. A page read whole, a document that is an image file and a document with no
  content but pictures keep the whole gate;
- source text recall: how much of the digital text layer of the pages a parser read is in its answer
  (`ParserOutput.source_text_recall`); `None` when there is no such text to compare with, never 0 for that. It is
  reported, not gated.
The thresholds and what a failure does are the operator's policy; there is no product default (I-09 확인 필요),
so the runtime cannot be built without one.
"""
from dataclasses import dataclass
from typing import Literal

from indexer.contract.enums import ElementType, RegionStatus
from indexer.contract.values import (
    CoverageGapReason,
)
from indexer.ingestion.model_build import ModelBuild

_MISSING = frozenset({CoverageGapReason.FAILED, CoverageGapReason.UNPROCESSED})


@dataclass(frozen=True)
class QualityPolicy:
    max_missing_unit_ratio: float
    max_failed_region_ratio: float
    on_failure: Literal["publish_with_warnings", "hold_for_review"]

    def __post_init__(self):
        for value in (self.max_missing_unit_ratio, self.max_failed_region_ratio):
            if not 0 <= value <= 1:
                raise ValueError("quality thresholds are ratios between 0 and 1")


@dataclass(frozen=True)
class QualityReport:
    missing_unit_ratio: float | None
    failed_region_ratio: float | None
    source_text_recall: float | None
    passed: bool
    warnings: tuple[str, ...]
    held: bool  # failed and the policy holds the document for review


def _missing(build: ModelBuild) -> int:
    missing = 0
    for unit in build.source_units:
        coverage = build.evidence_coverage.get(unit.source_unit_id, [])
        if coverage and all(item.extracted.state != "complete" and _MISSING & set(item.extracted.reasons)
                            for item in coverage):
            missing += 1
    return missing


def _has_content(build: ModelBuild) -> bool:
    """Whether anything valid was extracted that is neither a picture's own reading nor a label the system made for
    the structure (a slide's number): text or a table the source holds. A document with none (made of pictures alone)
    is judged by the whole gate, its pictures included."""
    pictures = build.picture_regions | build.structural_regions
    by_id = {region.region_id: region for region in build.regions}
    return any(((element.text or "").strip() or element.element_type == ElementType.TABLE)
               and not any(by_id[ref].region_id in pictures for ref in element.region_ids if ref in by_id)
               for element in build.elements)


def evaluate(build: ModelBuild, policy: QualityPolicy, source_text_recall: float | None = None) -> QualityReport:
    """The gate over the built model. `source_text_recall` (`ParserOutput.source_text_recall`) is reported, not
    gated: the policy has no threshold for it."""
    units = len(build.source_units)
    missing = _missing(build)
    structural = {region.region_id for region in build.regions if region.region_id in build.structural_regions}
    # a label the system made for the structure is no region of the source: neither a share of it nor content
    regions = [region for region in build.regions if region.status != RegionStatus.EXCLUDED
               and region.region_id not in build.structural_regions
               and region.region_id not in build.unsupported_regions]  # nothing failed: never read
    if _has_content(build):  # the pictures' readings are a supplement to content the document has (module doc)
        regions = [region for region in regions if region.region_id not in build.picture_regions]
    failed = sum(region.status in (RegionStatus.FAILED, RegionStatus.DEFERRED) for region in regions)
    missing_ratio = missing / units if units else None
    failed_ratio = failed / len(regions) if regions else None
    warnings: list[str] = []
    if missing_ratio is not None and missing_ratio > policy.max_missing_unit_ratio:
        warnings.append(f"원본 단위 {units}개 중 {missing}개의 내용을 추출하지 못했습니다.")
    if failed_ratio is not None and failed_ratio > policy.max_failed_region_ratio:
        warnings.append(f"영역 {len(regions)}개 중 {failed}개를 처리하지 못했습니다.")
    if not any(not any(ref in structural for ref in element.region_ids) for element in build.elements):
        warnings.append("추출한 내용이 없습니다.")
    passed = not warnings
    return QualityReport(missing_ratio, failed_ratio, source_text_recall, passed, tuple(warnings),
                         held=not passed and policy.on_failure == "hold_for_review")
