"""In-memory ModelStore (reads `documents.documents` for `deleted_at`)."""
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from indexer.contract.common import DocumentId, ElementId, Generation, SourceUnitId
from indexer.contract.enums import ElementType
from indexer.contract.model import DocumentOverview, Element, ModelVersion, Relation
from indexer.contract.publication import DocumentGenerationState, ElementLineage
from indexer.contract.regions import EvidenceCoverage, SourceUnit
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import Continuation, Page
from indexer.store.base import (
    Clock,
    MemoryDatabase,
    cursor_binding,
    decode_cursor,
    encode_cursor,
    ensure_not_deleted,
    same_or_conflict,
    utc_now,
)
from indexer.store.errors import store_error
from indexer.store.lease import MemoryLeases
from indexer.store.model.interface import (
    LIST_ELEMENTS,
    UNSET,
    GenerationRecord,
    ReadableExtension,
    check_write,
    coverage_key,
    coverage_order,
    element_sort_key,
    readable,
    unit_without_coverage,
)

DOCUMENTS = "documents.documents"  # read: deleted_at of the document store's rows
ACTIVE = "publication.document_state"  # read: the active pointer of the publication store (4.1)
COUNTERS = "model.document_generations"
GENERATIONS = "model.generations"
SOURCE_UNITS = "model.source_units"
ELEMENTS = "model.elements"
RELATIONS = "model.relations"
COVERAGE = "model.coverage"
LINEAGE = "model.lineage"
OVERVIEW_ANALYSES = "model.overview_analyses"
_UNIT_ORDER = list(SourceUnitKind)


@dataclass(frozen=True)
class _Generation:
    status: str
    created_at: datetime
    sealed_at: datetime | None = None
    model_version: ModelVersion | None = None
    overview: DocumentOverview | None = None


class MemoryModelStore:
    def __init__(self, db: MemoryDatabase, *, clock: Clock = utc_now,
                 readable_extension: ReadableExtension | None = None):
        self._db, self._clock, self._readable = db, clock, readable_extension
        self.generation_leases = MemoryLeases(db, GENERATIONS, clock=clock)

    # --- write boundary ---

    def _live_document(self, document_id: DocumentId) -> None:
        row = self._db.table(DOCUMENTS).get(document_id)
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        ensure_not_deleted(row.deleted_at)

    def _preparing(self, document_id: DocumentId, generation: Generation, fencing_token: int) -> _Generation:
        """Checks of every worker write: live document, current lease token, generation still preparing."""
        self._live_document(document_id)
        row = self._db.table(GENERATIONS).get((document_id, generation))
        if row is None:
            raise store_error("RESOURCE_NOT_FOUND", "generation was not issued")
        self.generation_leases.verify((document_id, generation), fencing_token)
        if row.status != "preparing":
            raise store_error("GENERATION_NOT_PREPARING", "the generation is sealed")
        return row

    # --- generations ---

    def issue_generation(self, document_id: DocumentId) -> Generation:
        with self._db.transaction():
            self._live_document(document_id)
            generation = Generation(self._db.table(COUNTERS).get(document_id, 0) + 1)
            self._db.table(COUNTERS)[document_id] = generation
            self._db.table(GENERATIONS)[document_id, generation] = _Generation("preparing", self._clock())
            self.generation_leases.ensure((document_id, generation))
            return generation

    def generation_state(self, document_id: DocumentId) -> DocumentGenerationState | None:
        with self._db.transaction():
            document = self._db.table(DOCUMENTS).get(document_id)
            if document is None:
                return None
            active = self._db.table(ACTIVE).get(document_id)
            return DocumentGenerationState(document_id=document_id,
                                           active_generation=active.generation if active else None,
                                           active_publication_id=active.publication_id if active else None,
                                           latest_generation=self._db.table(COUNTERS).get(document_id),
                                           deleted_at=document.deleted_at)

    def get_generation(self, document_id: DocumentId, generation: Generation) -> GenerationRecord | None:
        with self._db.transaction():
            row = self._db.table(GENERATIONS).get((document_id, generation))
            return None if row is None else GenerationRecord(document_id, generation, row.status,
                                                             row.model_version, row.created_at, row.sealed_at)

    def write_generation(self, document_id: DocumentId, generation: Generation, *, fencing_token: int,
                         elements: Iterable[Element] = (), relations: Iterable[Relation] = (),
                         source_units: Iterable[SourceUnit] = (),
                         evidence_coverage: Mapping[SourceUnitId, Sequence[EvidenceCoverage]] | None = None,
                         overview: DocumentOverview | None = None, model_version: ModelVersion | None = None,
                         lineage: ElementLineage | None = None) -> None:
        write = check_write(document_id, generation, elements=elements, relations=relations,
                            source_units=source_units, evidence_coverage=evidence_coverage, overview=overview,
                            model_version=model_version, lineage=lineage)
        with self._db.transaction():
            row = self._preparing(document_id, generation, fencing_token)
            key = (document_id, generation)
            for unit in write.source_units:
                unit = unit_without_coverage(unit)
                table = self._db.table(SOURCE_UNITS)
                if not same_or_conflict(table.get((*key, unit.source_unit_id)), unit, "source unit"):
                    table[(*key, unit.source_unit_id)] = unit
            for unit_id, item in write.coverage:
                if (*key, unit_id) not in self._db.table(SOURCE_UNITS):
                    raise store_error("INVALID_REQUEST", "coverage of a source unit not written")
                table = self._db.table(COVERAGE)
                if not same_or_conflict(table.get((*key, *coverage_key(unit_id, item))), item, "coverage"):
                    table[(*key, *coverage_key(unit_id, item))] = item
            for element in write.elements:
                table = self._db.table(ELEMENTS)
                if not same_or_conflict(table.get((*key, element.element_id)), element, "element"):
                    table[(*key, element.element_id)] = element
            for relation in write.relations:
                table = self._db.table(RELATIONS)
                if not same_or_conflict(table.get((*key, relation.relation_id)), relation, "relation"):
                    table[(*key, relation.relation_id)] = relation
            if write.lineage is not None:
                table = self._db.table(LINEAGE)
                lineage_key = (document_id, write.lineage.to_generation, write.lineage.from_generation)
                if not same_or_conflict(table.get(lineage_key), write.lineage, "lineage"):
                    table[lineage_key] = write.lineage
            if write.overview is not None and not same_or_conflict(row.overview, write.overview, "overview"):
                row = replace(row, overview=write.overview)
            if write.model_version is not None and not same_or_conflict(row.model_version, write.model_version,
                                                                        "model version"):
                row = replace(row, model_version=write.model_version)
            self._db.table(GENERATIONS)[key] = row

    def seal_generation(self, document_id: DocumentId, generation: Generation, fencing_token: int) -> None:
        with self._db.transaction():
            row = self._db.table(GENERATIONS).get((document_id, generation))
            if row is not None and row.status == "sealed":
                return
            row = self._preparing(document_id, generation, fencing_token)
            if row.model_version is None or row.overview is None:
                raise store_error("INVALID_REQUEST", "a generation is sealed with its model version and overview")
            self._db.table(GENERATIONS)[document_id, generation] = replace(row, status="sealed",
                                                                           sealed_at=self._clock())

    # --- reads ---

    def get_element(self, document_id: DocumentId, generation: Generation, element_id: ElementId
                    ) -> Element | None:
        with self._db.transaction():
            element = self._db.table(ELEMENTS).get((document_id, generation, element_id))
            return readable(element, self._readable) if element else None

    def list_elements(self, document_id: DocumentId, generation: Generation, *,
                      element_type: ElementType | None = None, parent_element_id: ElementId | None = UNSET,
                      source_unit_id: SourceUnitId | None = None, cursor: str | None = None,
                      limit: int = 100) -> Page[Element]:
        conditions = {"document_id": document_id, "generation": generation, "element_type": element_type,
                      "parent": "*" if parent_element_id is UNSET else parent_element_id,
                      "source_unit_id": source_unit_id}
        binding = cursor_binding(LIST_ELEMENTS, conditions)
        after = decode_cursor(cursor, binding)
        with self._db.transaction():
            matching = [element for (doc, gen, _), element in self._db.table(ELEMENTS).items()
                        if doc == document_id and gen == generation
                        and (element_type is None or element.element_type == element_type)
                        and (parent_element_id is UNSET or element.parent_element_id == parent_element_id)
                        and (source_unit_id is None or any(location.source_unit_id == source_unit_id
                                                           for location in element.source_locations))]
            matching.sort(key=element_sort_key)
            if after is not None:
                matching = [element for element in matching if _position(element) > after]
            items = [readable(element, self._readable) for element in matching[:limit]]
            more = len(matching) > limit
            return Page(items=items, continuation=Continuation(
                has_more=more, next_cursor=encode_cursor(_position(items[-1]), binding) if more else None),
                total_count=None)

    def list_source_units(self, document_id: DocumentId, generation: Generation) -> list[SourceUnit]:
        with self._db.transaction():
            coverage = self.get_evidence_coverage(document_id, generation)
            units = [unit.model_copy(update={"evidence_coverage": coverage.get(unit.source_unit_id, [])})
                     for (doc, gen, _), unit in self._db.table(SOURCE_UNITS).items()
                     if doc == document_id and gen == generation]
            return sorted(units, key=lambda unit: (_UNIT_ORDER.index(unit.unit_kind), unit.ordinal))

    def get_evidence_coverage(self, document_id: DocumentId, generation: Generation
                              ) -> dict[SourceUnitId, list[EvidenceCoverage]]:
        with self._db.transaction():
            result: dict[SourceUnitId, list[EvidenceCoverage]] = {}
            for key in sorted(key for key in self._db.table(COVERAGE) if key[:2] == (document_id, generation)):
                result.setdefault(key[2], []).append(self._db.table(COVERAGE)[key])
            return {unit_id: sorted(items, key=coverage_order) for unit_id, items in result.items()}

    def put_overview_analysis(self, document_id: DocumentId, representation_version: str, language: str | None,
                              semantic_type: str | None) -> None:
        with self._db.transaction():
            self._live_document(document_id)
            self._db.table(OVERVIEW_ANALYSES).setdefault((document_id, representation_version),
                                                         (language, semantic_type))

    def get_overview_analyses(self, document_id: DocumentId, representation_versions: Sequence[str]
                              ) -> dict[str, tuple[str | None, str | None]]:
        with self._db.transaction():
            table = self._db.table(OVERVIEW_ANALYSES)
            return {version: table[(document_id, version)] for version in representation_versions
                    if (document_id, version) in table}

    def complete_overview(self, document_id: DocumentId, generation: Generation, semantic_type: str | None) -> None:
        with self._db.transaction():
            self._live_document(document_id)
            row = self._db.table(GENERATIONS).get((document_id, generation))
            if row is None or row.overview is None:
                raise store_error("RESOURCE_NOT_FOUND", "the generation has no overview")
            current = row.overview.semantic_type
            if current == semantic_type:
                return
            active = self._db.table(ACTIVE).get(document_id)
            if current is not None or (active is not None and generation <= active.generation):
                raise store_error("GENERATION_NOT_PREPARING", "the generation is published or already completed")
            self._db.table(GENERATIONS)[(document_id, generation)] = replace(
                row, overview=row.overview.model_copy(update={"semantic_type": semantic_type}))

    def get_overview(self, document_id: DocumentId, generation: Generation) -> DocumentOverview | None:
        with self._db.transaction():
            row = self._db.table(GENERATIONS).get((document_id, generation))
            return row.overview if row else None

    def list_relations(self, document_id: DocumentId, generation: Generation) -> list[Relation]:
        with self._db.transaction():
            return [relation for key, relation in sorted(self._db.table(RELATIONS).items())
                    if key[:2] == (document_id, generation)]

    def get_lineage(self, document_id: DocumentId, from_generation: Generation, to_generation: Generation
                    ) -> ElementLineage | None:
        with self._db.transaction():
            return self._db.table(LINEAGE).get((document_id, to_generation, from_generation))


def _position(element: Element) -> str:
    parent, order, element_id = element_sort_key(element)
    return f"{parent}\x00{order:012d}\x00{element_id}"


