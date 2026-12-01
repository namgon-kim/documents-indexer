"""ModelStore and DatasetStore (contract 4.5, 11.1 `store.model`; plan P-03, P-05, P-17).

Generations (plan P-05 구현 결정)
- `issue_generation` allocates the next generation of a document under the document's counter row: 1, 2, ...
  (contract 1.1, 4.1 `latest_generation`). `generation_state` joins the active pointer the publication store
  writes on commit (`store.publication`), so both stores report the same 4.1 view.
- An issued generation is `preparing`. Writes carry the fencing token of the generation lease
  (`generation_leases`, keyed by `(document_id, generation)`, `store.lease`) and are checked at the write
  boundary (`STALE_WORKER`), together with the document's `deleted_at` (`DOCUMENT_NOT_FOUND`).
- `seal_generation` ends preparation: a sealed generation never changes (`GENERATION_NOT_PREPARING`). The
  publication store's `mark_ready` checks the seal before a manifest becomes `ready`.

Writes
- `write_generation` may be called several times (split loading). Every component is keyed (elements by
  `element_id`, relations by `relation_id`, source units by id, coverage by source unit + region + evidence
  kind, overview/model version/lineage once per generation); writing the same content again is a no-op and
  other content under the same key is rejected (`same_or_conflict`), so an `ElementId` collision in a document
  is caught here (plan P-02 step 4).
- `evidence_coverage` is stored apart from the source unit records and joined back on reading.

Reads
- Reads take the generation explicitly for now. Snapshot visibility (`snapshot_id`), the `AccessFilter` of
  `list_elements` and `LatestResolution` come with the publication store and snapshots (plan P-07, P-09).
- An extension whose type and version the reader does not accept (`readable_extension`) is dropped and the
  element read with its common skeleton only (contract 2.2, plan P-03 step 5). Elements of unknown types are
  always read that way (`contract.model.Element`).

Datasets (plan P-17 구현 결정)
- `prepare_dataset` records the dataset of a preparing generation. `append_rows(dataset_id, batch_key, rows)`
  applies a batch once: the same key with the same rows is a no-op (returns False), the same key with other
  rows is `DATASET_BATCH_CONFLICT`, and a row index already loaded by another batch is a conflict as well.
- `mark_dataset_ready` locks the dataset after checking every row `0..row_count-1` is present; afterwards no
  rows are written (`DATASET_NOT_PREPARING`). `execute` (6.5 structured query plans) is not implemented yet.
"""
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

from indexer.contract.common import DatasetId, DocumentId, ElementId, Generation, SourceUnitId
from indexer.contract.enums import ElementType
from indexer.contract.model import Dataset, DatasetRow, DocumentOverview, Element, ModelVersion, Relation
from indexer.contract.publication import DocumentGenerationState, ElementLineage
from indexer.contract.query import QueryPlan, QueryResult
from indexer.contract.regions import EvidenceCoverage, SourceUnit
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import Page
from indexer.store.errors import store_error
from indexer.store.lease import Leases

LIST_ELEMENTS = "model.list_elements"
GenerationStatus = Literal["preparing", "sealed"]
ReadableExtension = Callable[[ElementType, str], bool]
_UNSET: Any = object()


@dataclass(frozen=True)
class GenerationRecord:
    document_id: DocumentId
    generation: Generation
    status: GenerationStatus
    model_version: ModelVersion | None
    created_at: datetime
    sealed_at: datetime | None


@dataclass(frozen=True)
class DatasetRecord:
    dataset: Dataset
    status: Literal["preparing", "ready"]
    loaded_rows: int


@dataclass(frozen=True)
class GenerationWrite:
    """The checked content of one `write_generation` call."""
    elements: list[Element]
    relations: list[Relation]
    source_units: list[SourceUnit]
    coverage: list[tuple[SourceUnitId, EvidenceCoverage]]
    overview: DocumentOverview | None
    model_version: ModelVersion | None
    lineage: ElementLineage | None


def check_write(document_id: DocumentId, generation: Generation, *, elements: Iterable[Element],
                relations: Iterable[Relation], source_units: Iterable[SourceUnit],
                evidence_coverage: Mapping[SourceUnitId, Sequence[EvidenceCoverage]] | None,
                overview: DocumentOverview | None, model_version: ModelVersion | None,
                lineage: ElementLineage | None) -> GenerationWrite:
    """Shape checks shared by both implementations: every component belongs to this document generation and
    no key repeats with other content inside the call."""
    elements, relations, source_units = list(elements), list(relations), list(source_units)

    def fail(message: str):
        raise store_error("INVALID_REQUEST", message)

    for element in elements:
        if element.document_id != document_id or element.generation != generation:
            fail("element belongs to another document generation")
    for relation in relations:
        if relation.document_id != document_id or relation.generation != generation:
            fail("relation belongs to another document generation")
    for unit in source_units:
        if unit.document_id != document_id:
            fail("source unit belongs to another document")
    coverage = [(unit_id, item) for unit_id, items in (evidence_coverage or {}).items() for item in items]
    if any(item.generation != generation for _, item in coverage):
        fail("evidence coverage belongs to another generation")
    if overview is not None and (overview.document_id != document_id or overview.generation != generation):
        fail("overview belongs to another document generation")
    if lineage is not None and (lineage.document_id != document_id or lineage.to_generation != generation):
        fail("lineage must lead into this generation")
    for what, pairs in (("element", [(e.element_id, e) for e in elements]),
                        ("relation", [(r.relation_id, r) for r in relations]),
                        ("source unit", [(u.source_unit_id, u) for u in source_units]),
                        ("coverage", [(coverage_key(unit_id, item), item) for unit_id, item in coverage])):
        seen: dict[Any, Any] = {}
        for key, value in pairs:
            if key in seen and seen[key].model_dump(mode="json") != value.model_dump(mode="json"):
                fail(f"{what} {key} appears twice with different content")
            seen[key] = value
    return GenerationWrite(elements, relations, source_units, coverage, overview, model_version, lineage)


def coverage_key(source_unit_id: SourceUnitId, item: EvidenceCoverage) -> tuple[str, str, str]:
    return source_unit_id, item.region_id or "", item.evidence_kind.value


_KIND_ORDER = {kind: index for index, kind in enumerate(EvidenceKind)}


def coverage_order(item: EvidenceCoverage) -> tuple[str, int]:
    """Stored coverage of a unit is returned per region (unit-wide first) in `EvidenceKind` order."""
    return item.region_id or "", _KIND_ORDER[item.evidence_kind]


def unit_without_coverage(unit: SourceUnit) -> SourceUnit:
    return unit.model_copy(update={"evidence_coverage": []})


def readable(element: Element, readable_extension: ReadableExtension | None) -> Element:
    """Drop an extension the reader cannot interpret (contract 2.2)."""
    extension = element.extension
    if extension is None or readable_extension is None or readable_extension(extension.type, extension.version):
        return element
    data = element.to_contract()
    data.pop("extension")
    return Element.model_validate(data)


def element_sort_key(element: Element) -> tuple[str, int, str]:
    return element.parent_element_id or "", element.order, element.element_id


def check_rows(dataset: Dataset, rows: Sequence[DatasetRow]) -> None:
    indexes = [row.row_index for row in rows]
    if len(set(indexes)) != len(indexes):
        raise store_error("INVALID_REQUEST", "a row index appears twice in the batch")
    if any(index >= dataset.row_count for index in indexes):
        raise store_error("INVALID_REQUEST", "row index outside the dataset")
    ordinals = {column.ordinal for column in dataset.columns}
    if any(set(row.values) - ordinals for row in rows):
        raise store_error("INVALID_REQUEST", "row values must be keyed by dataset column ordinals")


class ModelStore(Protocol):
    generation_leases: Leases

    def issue_generation(self, document_id: DocumentId) -> Generation:
        """Next generation of the document (1 first), `preparing`. `DOCUMENT_NOT_FOUND` for a missing or
        deleted document."""

    def generation_state(self, document_id: DocumentId) -> DocumentGenerationState | None:
        """4.1 view: `latest_generation` from issuance, the active pointer from the publication store."""

    def get_generation(self, document_id: DocumentId, generation: Generation) -> GenerationRecord | None: ...

    def write_generation(self, document_id: DocumentId, generation: Generation, *, fencing_token: int,
                         elements: Iterable[Element] = (), relations: Iterable[Relation] = (),
                         source_units: Iterable[SourceUnit] = (),
                         evidence_coverage: Mapping[SourceUnitId, Sequence[EvidenceCoverage]] | None = None,
                         overview: DocumentOverview | None = None, model_version: ModelVersion | None = None,
                         lineage: ElementLineage | None = None) -> None:
        """Contract 4.5 `write_generation` (entities and mentions come with plan P-16)."""

    def seal_generation(self, document_id: DocumentId, generation: Generation, fencing_token: int) -> None:
        """Ends preparation (idempotent). Needs the model version and the overview (with capabilities)."""

    def get_element(self, document_id: DocumentId, generation: Generation, element_id: ElementId
                    ) -> Element | None: ...

    def list_elements(self, document_id: DocumentId, generation: Generation, *,
                      element_type: ElementType | None = None, parent_element_id: ElementId | None = _UNSET,
                      source_unit_id: SourceUnitId | None = None, cursor: str | None = None,
                      limit: int = 100) -> Page[Element]:
        """Ordered by (parent, order, element id): under one parent this is reading order. Passing
        `parent_element_id=None` lists top-level elements; omitting it lists all."""

    def list_source_units(self, document_id: DocumentId, generation: Generation) -> list[SourceUnit]:
        """With their `evidence_coverage`, in (unit kind, ordinal) order."""

    def get_evidence_coverage(self, document_id: DocumentId, generation: Generation
                              ) -> dict[SourceUnitId, list[EvidenceCoverage]]: ...

    def get_overview(self, document_id: DocumentId, generation: Generation) -> DocumentOverview | None: ...

    def list_relations(self, document_id: DocumentId, generation: Generation) -> list[Relation]: ...

    def get_lineage(self, document_id: DocumentId, from_generation: Generation, to_generation: Generation
                    ) -> ElementLineage | None: ...


class DatasetStore(Protocol):
    def prepare_dataset(self, dataset: Dataset, fencing_token: int) -> None: ...

    def append_rows(self, dataset_id: DatasetId, batch_key: str, rows: Sequence[DatasetRow],
                    fencing_token: int) -> bool:
        """True when the batch was applied now, False when the same batch was already applied."""

    def mark_dataset_ready(self, dataset_id: DatasetId, fencing_token: int) -> None: ...

    def get_dataset(self, dataset_id: DatasetId) -> DatasetRecord | None: ...

    def list_rows(self, dataset_id: DatasetId, start_row: int = 0, limit: int = 1000) -> list[DatasetRow]: ...

    def execute(self, snapshot_id: str, plan: QueryPlan) -> QueryResult:
        """Contract 4.5/6.5 (`store.model.query`). The caller (`access`, tool executor) has judged the target's
        document; the store checks the snapshot shows the target generation and runs the plan."""


UNSET = _UNSET
