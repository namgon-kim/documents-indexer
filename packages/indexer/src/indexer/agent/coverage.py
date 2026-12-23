"""The three completeness axes of a requirement (contract 7.6; plan A-05), computed by code.

- `scope`: the target set is fixed — the scope resolution ran (the snapshot's documents in the requested scope
  that the requester can access now) and the goal has no unresolved ambiguity (`ambiguous_scope`).
- `source_processing`: over `relevant_source.ranges` (accessible documents only; a document that became
  inaccessible leaves the ranges without a trace, 7.6), the snapshot generation's `EvidenceCoverage` of the
  requirement's evidence kinds is `extracted` and `validated` `complete` where the content may be (`may_contain`
  not `no`), and the index channels the requirement's checks use are ready. Implementation decision (progress
  note of the search stage): the channel state comes from the publication manifest (`ChannelPublication`), the
  source of truth for indexing, not from the coverage sealed at extraction. A dense space the document's
  publication does not provide is a normal non-provision and not required; a provided space that failed is.
  A document without a visible publication is `unknown` (`not_published`). An empty target set is complete.
- `execution`: at least one required check and all of them `completed` or `substituted`.
"""
from collections.abc import Iterable

from indexer.contract.agent import Check, CheckState, RelevantSource
from indexer.contract.capabilities import SearchChannel
from indexer.contract.common import DocumentId
from indexer.contract.enums import CheckType
from indexer.contract.publication import PublicationManifest, ReadSnapshot
from indexer.contract.regions import EvidenceCoverage
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import Completeness, CoverageGapReason, SourceRange
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore, SnapshotDocument

COMPLETE = Completeness(state="complete", reasons=[])
TEXT_KINDS = (EvidenceKind.BODY_TEXT, EvidenceKind.TABLE_VALUE)
TABLE_KINDS = (EvidenceKind.TABLE_VALUE,)
SEARCH_CHECKS = frozenset({CheckType.RANKED_SEARCH, CheckType.TARGET_IDENTIFICATION})
_STATE_REASON = {CheckState.FAILED: CoverageGapReason.METHOD_FAILED,
                 CheckState.UNSUPPORTED: CoverageGapReason.CAPABILITY_MISSING,
                 CheckState.EXHAUSTED: CoverageGapReason.METHOD_INCOMPLETE}


def incomplete(state: str, reasons: Iterable[CoverageGapReason], ranges=None) -> Completeness:
    reasons = list(dict.fromkeys(reasons)) or [CoverageGapReason.UNKNOWN]
    return Completeness(state=state, reasons=reasons, **({"unconfirmed_ranges": list(ranges)} if ranges else {}))


class SourceFacts:
    """Cached snapshot-side reads (fixed for the run): the snapshot's documents, manifests and coverage."""

    def __init__(self, publication: PublicationStore, models: ModelStore, snapshot: ReadSnapshot):
        self.publication, self.models, self.snapshot = publication, models, snapshot
        self._documents: dict[DocumentId, SnapshotDocument] | None = None
        self._manifests: dict[str, PublicationManifest | None] = {}
        self._coverage: dict[tuple, dict] = {}

    def documents(self) -> dict[DocumentId, SnapshotDocument]:
        if self._documents is None:
            self._documents = {row.visibility.document_id: row
                               for row in self.publication.snapshot_documents(self.snapshot.snapshot_id)}
        return self._documents

    def manifest(self, publication_id: str) -> PublicationManifest | None:
        if publication_id not in self._manifests:
            self._manifests[publication_id] = self.publication.get(publication_id)
        return self._manifests[publication_id]

    def coverage(self, document_id: DocumentId, generation: int) -> dict:
        key = (document_id, generation)
        if key not in self._coverage:
            self._coverage[key] = self.models.get_evidence_coverage(document_id, generation)
        return self._coverage[key]


def execution_of(checks: list[Check], *, limit_exhausted: bool = False) -> Completeness:
    required = [check for check in checks if check.necessity == "required"]
    if not required:
        return incomplete("unknown", [CoverageGapReason.METHOD_INCOMPLETE])
    open_checks = [check for check in required if check.state not in (CheckState.COMPLETED, CheckState.SUBSTITUTED)]
    if not open_checks:
        return COMPLETE
    reasons = [_STATE_REASON.get(check.state, CoverageGapReason.METHOD_INCOMPLETE) for check in open_checks]
    if limit_exhausted:
        reasons.append(CoverageGapReason.LIMIT_EXHAUSTED)
    return incomplete("partial", reasons)


def scope_of(checks: list[Check], ambiguous: bool) -> Completeness:
    resolved = any(check.check_type == CheckType.SCOPE_RESOLUTION and check.state == CheckState.COMPLETED
                   for check in checks)
    if not resolved:
        return incomplete("unknown", [CoverageGapReason.METHOD_INCOMPLETE])
    if ambiguous:
        return incomplete("partial", [CoverageGapReason.AMBIGUOUS_SCOPE])
    return COMPLETE


def _item_applies(item: EvidenceCoverage, kinds: tuple, units: set[str], unit_id: str) -> bool:
    return item.evidence_kind in kinds and item.may_contain != "no" and (not units or unit_id in units)


def source_processing_of(source: RelevantSource | None, checks: list[Check], facts: SourceFacts) -> Completeness:
    if source is None:
        return incomplete("unknown", [CoverageGapReason.METHOD_INCOMPLETE])
    if not source.ranges:
        return COMPLETE  # a confirmed empty target set (4.9 빈 범위)
    kinds = tuple(source.evidence_kinds)
    types = {check.check_type for check in checks if check.necessity == "required"}
    lexical = bool(types & (SEARCH_CHECKS | {CheckType.EXACT_MATCH_SCAN}))
    dense = bool(types & SEARCH_CHECKS)
    reasons: list[CoverageGapReason] = []
    unconfirmed: list[SourceRange] = []
    unknown = False
    for source_range in source.ranges:
        row = facts.documents().get(source_range.document_id)
        visibility = row.visibility if row else None
        if row is None or visibility.visible_generation is None or row.publication_id is None:
            unknown = True
            reasons.append(CoverageGapReason.NOT_PUBLISHED)
            unconfirmed.append(source_range)
            continue
        problems: list[CoverageGapReason] = []
        units = set(source_range.source_unit_ids or ())
        found = False
        for unit_id, items in facts.coverage(source_range.document_id, visibility.visible_generation).items():
            for item in items:
                if not _item_applies(item, kinds, units, unit_id):
                    continue
                found = True
                if item.extracted.state != "complete":
                    problems += item.extracted.reasons or [CoverageGapReason.UNKNOWN]
                if item.validated.state != "complete":
                    # What was extracted counts as read (1.5): that a reading is degraded is no gap in the
                    # processing of the source. Whatever else kept it from validating still is.
                    reasons_left = [reason for reason in item.validated.reasons
                                    if reason != CoverageGapReason.DEGRADED_PROPERTY]
                    problems += reasons_left if item.validated.reasons else [CoverageGapReason.UNKNOWN]
                if set(item.unverified_properties) & set(source.required_properties):
                    problems.append(CoverageGapReason.DEGRADED_PROPERTY)
        if not found:
            problems.append(CoverageGapReason.UNKNOWN)
        manifest = facts.manifest(row.publication_id)
        if manifest is not None and (lexical or dense):
            for channel in manifest.channels:
                needed = (channel.channel == SearchChannel.LEXICAL and lexical) or (
                    channel.channel == SearchChannel.DENSE and dense and any(
                        space.embedding_contract == channel.embedding_contract
                        for space in facts.snapshot.embedding_spaces))
                if needed and channel.state != "ready":
                    problems.append(CoverageGapReason.INDEX_PENDING)
        if problems:
            reasons += problems
            unconfirmed.append(source_range)
    if not reasons:
        return COMPLETE
    return incomplete("unknown" if unknown and len(unconfirmed) == len(source.ranges) else "partial", reasons,
                      unconfirmed)


