"""PostgreSQL ModelStore and DatasetStore (schema `model`; reads `documents.documents` for `deleted_at`).

Lock order of every worker write: the document row (`FOR SHARE`, deletion check), then the generation row
(`FOR UPDATE`, lease token and status), then the dataset row (`FOR UPDATE`) for dataset writes. Keyed rows
are inserted with `ON CONFLICT DO NOTHING` and compared with the stored row when nothing was inserted.
"""
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.common import DatasetId, DocumentId, ElementId, Generation, SourceUnitId
from indexer.contract.enums import ElementType
from indexer.contract.model import (
    Dataset,
    DatasetRow,
    DocumentOverview,
    Element,
    ModelVersion,
    Relation,
    read_relation,
)
from indexer.contract.publication import DocumentGenerationState, ElementLineage, LineageMapping
from indexer.contract.query import QueryPlan, QueryResult
from indexer.contract.regions import EvidenceCoverage, SourceUnit
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import Continuation, Page
from indexer.store.base import (
    Clock,
    cursor_binding,
    decode_cursor,
    encode_cursor,
    ensure_not_deleted,
    same_or_conflict,
    utc_now,
)
from indexer.store.db import Database, jsonb
from indexer.store.errors import store_error
from indexer.store.lease import LeaseTable, PostgresLeases
from indexer.store.model.interface import (
    LIST_ELEMENTS,
    UNSET,
    DatasetRecord,
    GenerationRecord,
    ReadableExtension,
    check_rows,
    check_write,
    coverage_key,
    coverage_order,
    readable,
    unit_without_coverage,
)
from indexer.store.model.query import check_visible, compile_plan, dataset_of, result_of
from indexer.store.model.query_sql import summarize

GENERATION_LEASES = LeaseTable("{model}.generations", ("document_id", "generation"))
_UNIT_ORDER = [kind.value for kind in SourceUnitKind]
_SKELETON = ("style", "source_locations", "region_ids", "provenance")


def _element_row(element: Element) -> dict[str, Any]:
    data = element.to_contract()
    extension = data.get("extension")
    return {"element_id": element.element_id, "element_type": str(element.element_type),
            "text_role": data.get("text_role"), "parent_element_id": element.parent_element_id,
            "ord": element.order, "text": element.text, "quality_status": element.quality_status.value,
            "source_unit_ids": sorted({location.source_unit_id for location in element.source_locations}),
            "skeleton": jsonb({name: data[name] for name in _SKELETON if name in data}),
            "extension_type": extension["type"] if extension else None,
            "extension_version": extension["version"] if extension else None,
            "extension_data": jsonb(extension["data"]) if extension else None}


def _element(row: dict, document_id: str, generation: int) -> Element:
    data = {"element_id": row["element_id"], "document_id": document_id, "generation": generation,
            "element_type": row["element_type"], "parent_element_id": row["parent_element_id"],
            "order": row["ord"], "text": row["text"], "quality_status": row["quality_status"], **row["skeleton"]}
    if row["text_role"] is not None:
        data["text_role"] = row["text_role"]
    if row["extension_type"] is not None:
        data["extension"] = {"type": row["extension_type"], "version": row["extension_version"],
                             "data": row["extension_data"]}
    return Element.model_validate(data)


def _position(row_or_element) -> str:
    if isinstance(row_or_element, Element):
        parent, order, element_id = (row_or_element.parent_element_id or "", row_or_element.order,
                                     row_or_element.element_id)
    else:
        parent, order, element_id = row_or_element
    return f"{parent}\x00{order:012d}\x00{element_id}"


def _unposition(value: str) -> tuple[str, int, str]:
    parent, order, element_id = value.split("\x00")
    return parent, int(order), element_id


class PostgresModelStore:
    def __init__(self, db: Database, *, clock: Clock = utc_now, readable_extension: ReadableExtension | None = None):
        self._db, self._clock, self._readable = db, clock, readable_extension
        self.generation_leases = PostgresLeases(db, GENERATION_LEASES, clock=clock)

    # --- write boundary ---

    def _live_document(self, conn, document_id: DocumentId) -> None:
        row = self._db.one(conn, "SELECT deleted_at FROM {documents}.documents WHERE document_id = %s FOR SHARE",
                           (document_id,))
        if row is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        ensure_not_deleted(row["deleted_at"])

    def _preparing(self, conn, document_id: DocumentId, generation: Generation, fencing_token: int) -> dict:
        """Write boundary of a generation: the lease row is locked first and the generation status is read after
        it, so a write that waited for a seal (which holds the same lease row) sees `sealed`."""
        self._live_document(conn, document_id)
        exists = self._db.one(conn, "SELECT 1 FROM {model}.generations WHERE document_id = %s AND generation = %s",
                              (document_id, generation))
        if exists is None:
            raise store_error("RESOURCE_NOT_FOUND", "generation was not issued")
        self.generation_leases.verify(conn, (document_id, generation), fencing_token)
        row = self._db.one(conn, """SELECT status, model_version, overview FROM {model}.generations
            WHERE document_id = %s AND generation = %s FOR UPDATE""", (document_id, generation))
        if row["status"] != "preparing":
            raise store_error("GENERATION_NOT_PREPARING", "the generation is sealed")
        return row

    def _insert_once(self, conn, sql: str, params: tuple | dict, select: str, key: tuple, candidate, existing_of,
                     what: str) -> None:
        if self._db.run(conn, sql, params):
            return
        stored = self._db.one(conn, select, key)
        same_or_conflict(existing_of(stored) if stored else None, candidate, what)

    # --- generations ---

    def issue_generation(self, document_id: DocumentId) -> Generation:
        with self._db.transaction() as conn:
            self._live_document(conn, document_id)
            row = self._db.one(conn, """INSERT INTO {model}.document_generations (document_id, latest_generation)
                VALUES (%s, 1) ON CONFLICT (document_id)
                DO UPDATE SET latest_generation = {model}.document_generations.latest_generation + 1
                RETURNING latest_generation""", (document_id,))
            generation = Generation(row["latest_generation"])
            self._db.run(conn, """INSERT INTO {model}.generations (document_id, generation, status, created_at)
                VALUES (%s, %s, 'preparing', %s)""", (document_id, generation, self._clock()))
            return generation

    def generation_state(self, document_id: DocumentId) -> DocumentGenerationState | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT d.deleted_at, g.latest_generation, a.active_generation,
                a.active_publication_id FROM {documents}.documents d
                LEFT JOIN {model}.document_generations g ON g.document_id = d.document_id
                LEFT JOIN {publication}.document_state a ON a.document_id = d.document_id
                WHERE d.document_id = %s""", (document_id,))
            if row is None:
                return None
            return DocumentGenerationState(document_id=document_id, active_generation=row["active_generation"],
                                           active_publication_id=row["active_publication_id"],
                                           latest_generation=row["latest_generation"], deleted_at=row["deleted_at"])

    def get_generation(self, document_id: DocumentId, generation: Generation) -> GenerationRecord | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT status, model_version, created_at, sealed_at FROM {model}.generations
                WHERE document_id = %s AND generation = %s""", (document_id, generation))
            if row is None:
                return None
            version = ModelVersion.model_validate(row["model_version"]) if row["model_version"] else None
            return GenerationRecord(document_id, generation, row["status"], version, row["created_at"],
                                    row["sealed_at"])

    def write_generation(self, document_id: DocumentId, generation: Generation, *, fencing_token: int,
                         elements: Iterable[Element] = (), relations: Iterable[Relation] = (),
                         source_units: Iterable[SourceUnit] = (),
                         evidence_coverage: Mapping[SourceUnitId, Sequence[EvidenceCoverage]] | None = None,
                         overview: DocumentOverview | None = None, model_version: ModelVersion | None = None,
                         lineage: ElementLineage | None = None) -> None:
        write = check_write(document_id, generation, elements=elements, relations=relations,
                            source_units=source_units, evidence_coverage=evidence_coverage, overview=overview,
                            model_version=model_version, lineage=lineage)
        key = (document_id, generation)
        with self._db.transaction() as conn:
            row = self._preparing(conn, document_id, generation, fencing_token)
            for unit in write.source_units:
                unit = unit_without_coverage(unit)
                self._insert_once(
                    conn, """INSERT INTO {model}.source_units (document_id, generation, source_unit_id, unit_kind,
                        ordinal, record) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (*key, unit.source_unit_id, unit.unit_kind.value, unit.ordinal, jsonb(unit.to_contract())),
                    """SELECT record FROM {model}.source_units WHERE document_id = %s AND generation = %s
                        AND source_unit_id = %s""", (*key, unit.source_unit_id), unit,
                    lambda stored: SourceUnit.model_validate(stored["record"]), "source unit")
            for unit_id, item in write.coverage:
                unit_key = coverage_key(unit_id, item)
                exists = self._db.one(conn, """SELECT 1 FROM {model}.source_units WHERE document_id = %s
                    AND generation = %s AND source_unit_id = %s""", (*key, unit_id))
                if exists is None:
                    raise store_error("INVALID_REQUEST", "coverage of a source unit not written")
                self._insert_once(
                    conn, """INSERT INTO {model}.coverage (document_id, generation, source_unit_id, region_id,
                        evidence_kind, record) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (*key, *unit_key, jsonb(item.to_contract())),
                    """SELECT record FROM {model}.coverage WHERE document_id = %s AND generation = %s
                        AND source_unit_id = %s AND region_id = %s AND evidence_kind = %s""", (*key, *unit_key),
                    item, lambda stored: EvidenceCoverage.model_validate(stored["record"]), "coverage")
            for element in write.elements:
                values = _element_row(element)
                self._insert_once(
                    conn, """INSERT INTO {model}.elements (document_id, generation, element_id, element_type,
                        text_role, parent_element_id, ord, text, quality_status, source_unit_ids, skeleton,
                        extension_type, extension_version, extension_data)
                        VALUES (%(document_id)s, %(generation)s, %(element_id)s, %(element_type)s, %(text_role)s,
                        %(parent_element_id)s, %(ord)s, %(text)s, %(quality_status)s, %(source_unit_ids)s,
                        %(skeleton)s, %(extension_type)s, %(extension_version)s, %(extension_data)s)
                        ON CONFLICT DO NOTHING""",
                    {**values, "document_id": document_id, "generation": generation},
                    """SELECT * FROM {model}.elements WHERE document_id = %s AND generation = %s
                        AND element_id = %s""", (*key, element.element_id), element,
                    lambda stored: _element(stored, document_id, generation), "element")
            for relation in write.relations:
                self._insert_once(
                    conn, """INSERT INTO {model}.relations (document_id, generation, relation_id, relation_type,
                        record) VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (*key, relation.relation_id, relation.relation_type.value, jsonb(relation.to_contract())),
                    """SELECT record FROM {model}.relations WHERE document_id = %s AND generation = %s
                        AND relation_id = %s""", (*key, relation.relation_id), relation,
                    lambda stored: read_relation(stored["record"]), "relation")
            if write.lineage is not None:
                lineage = write.lineage
                self._insert_once(
                    conn, """INSERT INTO {model}.lineage (document_id, from_generation, to_generation, mappings)
                        VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (document_id, lineage.from_generation, lineage.to_generation,
                     jsonb([mapping.to_contract() for mapping in lineage.mappings])),
                    """SELECT * FROM {model}.lineage WHERE document_id = %s AND from_generation = %s
                        AND to_generation = %s""", (document_id, lineage.from_generation, lineage.to_generation),
                    lineage, lambda stored: _lineage(stored), "lineage")
            for column, value, model in (("overview", write.overview, DocumentOverview),
                                         ("model_version", write.model_version, ModelVersion)):
                if value is None:
                    continue
                stored = model.model_validate(row[column]) if row[column] is not None else None
                if not same_or_conflict(stored, value, column.replace("_", " ")):
                    self._db.run(conn, f"""UPDATE {{model}}.generations SET {column} = %s
                        WHERE document_id = %s AND generation = %s""", (jsonb(value.to_contract()), *key))

    def seal_generation(self, document_id: DocumentId, generation: Generation, fencing_token: int) -> None:
        with self._db.transaction() as conn:
            current = self._db.one(conn, """SELECT status FROM {model}.generations
                WHERE document_id = %s AND generation = %s""", (document_id, generation))
            if current is not None and current["status"] == "sealed":
                return
            row = self._preparing(conn, document_id, generation, fencing_token)
            if row["model_version"] is None or row["overview"] is None:
                raise store_error("INVALID_REQUEST", "a generation is sealed with its model version and overview")
            self._db.run(conn, """UPDATE {model}.generations SET status = 'sealed', sealed_at = %s
                WHERE document_id = %s AND generation = %s""", (self._clock(), document_id, generation))

    # --- reads ---

    def get_element(self, document_id: DocumentId, generation: Generation, element_id: ElementId
                    ) -> Element | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT * FROM {model}.elements WHERE document_id = %s AND generation = %s
                AND element_id = %s""", (document_id, generation, element_id))
            return readable(_element(row, document_id, generation), self._readable) if row else None

    def list_elements(self, document_id: DocumentId, generation: Generation, *,
                      element_type: ElementType | None = None, parent_element_id: ElementId | None = UNSET,
                      source_unit_id: SourceUnitId | None = None, cursor: str | None = None,
                      limit: int = 100) -> Page[Element]:
        conditions = {"document_id": document_id, "generation": generation, "element_type": element_type,
                      "parent": "*" if parent_element_id is UNSET else parent_element_id,
                      "source_unit_id": source_unit_id}
        binding = cursor_binding(LIST_ELEMENTS, conditions)
        after = decode_cursor(cursor, binding)
        clauses, params = ["document_id = %s", "generation = %s"], [document_id, generation]
        if element_type is not None:
            clauses.append("element_type = %s")
            params.append(str(element_type))
        if parent_element_id is not UNSET:
            clauses.append("coalesce(parent_element_id, '') = %s")
            params.append(parent_element_id or "")
        if source_unit_id is not None:
            clauses.append("%s = ANY(source_unit_ids)")
            params.append(source_unit_id)
        if after is not None:
            clauses.append("(coalesce(parent_element_id, ''), ord, element_id) > (%s, %s, %s)")
            params.extend(_unposition(after))
        with self._db.transaction() as conn:
            rows = self._db.all(conn, f"""SELECT * FROM {{model}}.elements WHERE {' AND '.join(clauses)}
                ORDER BY coalesce(parent_element_id, ''), ord, element_id LIMIT %s""", (*params, limit + 1))
        items = [readable(_element(row, document_id, generation), self._readable) for row in rows[:limit]]
        more = len(rows) > limit
        return Page(items=items, continuation=Continuation(
            has_more=more, next_cursor=encode_cursor(_position(items[-1]), binding) if more else None),
            total_count=None)

    def list_source_units(self, document_id: DocumentId, generation: Generation) -> list[SourceUnit]:
        coverage = self.get_evidence_coverage(document_id, generation)
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {model}.source_units WHERE document_id = %s
                AND generation = %s""", (document_id, generation))
        units = [SourceUnit.model_validate({**row["record"],
                                            "evidence_coverage": [item.to_contract() for item in coverage.get(
                                                row["record"]["source_unit_id"], [])]}) for row in rows]
        return sorted(units, key=lambda unit: (_UNIT_ORDER.index(unit.unit_kind.value), unit.ordinal))

    def get_evidence_coverage(self, document_id: DocumentId, generation: Generation
                              ) -> dict[SourceUnitId, list[EvidenceCoverage]]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT source_unit_id, record FROM {model}.coverage
                WHERE document_id = %s AND generation = %s ORDER BY source_unit_id, region_id, evidence_kind""",
                                (document_id, generation))
        result: dict[SourceUnitId, list[EvidenceCoverage]] = {}
        for row in rows:
            result.setdefault(row["source_unit_id"], []).append(EvidenceCoverage.model_validate(row["record"]))
        return {unit_id: sorted(items, key=coverage_order) for unit_id, items in result.items()}

    def get_overview(self, document_id: DocumentId, generation: Generation) -> DocumentOverview | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT overview FROM {model}.generations WHERE document_id = %s
                AND generation = %s""", (document_id, generation))
        return DocumentOverview.model_validate(row["overview"]) if row and row["overview"] else None

    def list_relations(self, document_id: DocumentId, generation: Generation) -> list[Relation]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {model}.relations WHERE document_id = %s
                AND generation = %s ORDER BY relation_id""", (document_id, generation))
        return [read_relation(row["record"]) for row in rows]

    def get_lineage(self, document_id: DocumentId, from_generation: Generation, to_generation: Generation
                    ) -> ElementLineage | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT * FROM {model}.lineage WHERE document_id = %s
                AND from_generation = %s AND to_generation = %s""", (document_id, from_generation, to_generation))
        return _lineage(row) if row else None


def _lineage(row: dict) -> ElementLineage:
    return ElementLineage(document_id=row["document_id"], from_generation=row["from_generation"],
                          to_generation=row["to_generation"],
                          mappings=[LineageMapping.model_validate(item) for item in row["mappings"]])


class PostgresDatasetStore:
    def __init__(self, db: Database, models: PostgresModelStore):
        self._db, self._models = db, models

    def _writable(self, conn, dataset_id: DatasetId, fencing_token: int) -> dict:
        found = self._db.one(conn, "SELECT document_id, generation FROM {model}.datasets WHERE dataset_id = %s",
                             (dataset_id,))
        if found is None:
            raise store_error("RESOURCE_NOT_FOUND", "dataset does not exist")
        self._models._preparing(conn, found["document_id"], found["generation"], fencing_token)
        row = self._db.one(conn, "SELECT * FROM {model}.datasets WHERE dataset_id = %s FOR UPDATE", (dataset_id,))
        if row["status"] != "preparing":
            raise store_error("DATASET_NOT_PREPARING", "the dataset is ready and does not change")
        return row

    def prepare_dataset(self, dataset: Dataset, fencing_token: int) -> None:
        with self._db.transaction() as conn:
            self._models._preparing(conn, dataset.document_id, dataset.generation, fencing_token)
            inserted = self._db.run(conn, """INSERT INTO {model}.datasets (dataset_id, document_id, generation,
                status, record, row_count) VALUES (%s, %s, %s, 'preparing', %s, %s) ON CONFLICT DO NOTHING""",
                                    (dataset.dataset_id, dataset.document_id, dataset.generation,
                                     jsonb(dataset.to_contract()), dataset.row_count))
            if not inserted:
                stored = self._db.one(conn, "SELECT record FROM {model}.datasets WHERE dataset_id = %s",
                                      (dataset.dataset_id,))
                same_or_conflict(Dataset.model_validate(stored["record"]), dataset, "dataset")

    def append_rows(self, dataset_id: DatasetId, batch_key: str, rows: Sequence[DatasetRow],
                    fencing_token: int) -> bool:
        content_hash = canonical_hash([row.to_contract() for row in rows])
        with self._db.transaction() as conn:
            dataset_row = self._writable(conn, dataset_id, fencing_token)
            existing = self._db.one(conn, """SELECT content_hash FROM {model}.dataset_batches
                WHERE dataset_id = %s AND batch_key = %s""", (dataset_id, batch_key))
            if existing is not None:
                if existing["content_hash"] != content_hash:
                    raise store_error("DATASET_BATCH_CONFLICT", "the batch key was loaded with other rows")
                return False
            check_rows(Dataset.model_validate(dataset_row["record"]), rows)
            taken = self._db.one(conn, """SELECT 1 FROM {model}.dataset_rows WHERE dataset_id = %s
                AND row_index = ANY(%s) LIMIT 1""", (dataset_id, [row.row_index for row in rows]))
            if taken is not None:
                raise store_error("DATASET_BATCH_CONFLICT", "a row index was loaded by another batch")
            self._db.run(conn, """INSERT INTO {model}.dataset_batches (dataset_id, batch_key, content_hash, row_count)
                VALUES (%s, %s, %s, %s)""", (dataset_id, batch_key, content_hash, len(rows)))
            for row in rows:
                data = row.to_contract()
                self._db.run(conn, """INSERT INTO {model}.dataset_rows (dataset_id, row_index, batch_key,
                    source_row, row_kind, hidden, "values") VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                             (dataset_id, row.row_index, batch_key, row.source_row, row.row_kind, row.hidden,
                              jsonb(data["values"])))
            return True

    def mark_dataset_ready(self, dataset_id: DatasetId, fencing_token: int) -> None:
        with self._db.transaction() as conn:
            current = self._db.one(conn, "SELECT status FROM {model}.datasets WHERE dataset_id = %s", (dataset_id,))
            if current is not None and current["status"] == "ready":
                return
            row = self._writable(conn, dataset_id, fencing_token)
            loaded = self._db.one(conn, "SELECT count(*) AS n FROM {model}.dataset_rows WHERE dataset_id = %s",
                                  (dataset_id,))["n"]
            if loaded != row["row_count"]:
                raise store_error("DATASET_INCOMPLETE", "not every dataset row is loaded")
            self._db.run(conn, "UPDATE {model}.datasets SET status = 'ready' WHERE dataset_id = %s", (dataset_id,))

    def get_dataset(self, dataset_id: DatasetId) -> DatasetRecord | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT d.record, d.status, (SELECT count(*) FROM {model}.dataset_rows r
                WHERE r.dataset_id = d.dataset_id) AS loaded FROM {model}.datasets d WHERE d.dataset_id = %s""",
                               (dataset_id,))
        return DatasetRecord(Dataset.model_validate(row["record"]), row["status"], row["loaded"]) if row else None

    def list_rows(self, dataset_id: DatasetId, start_row: int = 0, limit: int = 1000) -> list[DatasetRow]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT * FROM {model}.dataset_rows WHERE dataset_id = %s
                AND row_index >= %s ORDER BY row_index LIMIT %s""", (dataset_id, start_row, limit))
        return [DatasetRow(row_index=row["row_index"], values=row["values"], source_row=row["source_row"],
                           row_kind=row["row_kind"], hidden=row["hidden"]) for row in rows]

    def execute(self, snapshot_id: str, plan: QueryPlan) -> QueryResult:
        """Contract 4.5/6.5: the plan becomes parameterized SQL over the dataset rows (`query_sql`)."""
        from indexer.contract.publication import DocumentVisibility, ReadSnapshot

        with self._db.transaction() as conn:
            found = self._db.one(conn, "SELECT record FROM {publication}.snapshots WHERE snapshot_id = %s",
                                 (snapshot_id,))
            visible = self._db.one(conn, """SELECT record FROM {publication}.snapshot_documents
                WHERE snapshot_id = %s AND document_id = %s""", (snapshot_id, plan.target.document_id))
            check_visible(ReadSnapshot.model_validate(found["record"]) if found else None,
                          DocumentVisibility.model_validate(visible["record"]).visible_generation if visible else None,
                          plan, self._models._clock())
            target = plan.target
            dataset_id = dataset_of(self._models.get_element(target.document_id, target.generation,
                                                             target.element_id), plan)
            row = self._db.one(conn, "SELECT record, status FROM {model}.datasets WHERE dataset_id = %s",
                               (dataset_id,))
            if row is None or row["status"] != "ready":
                raise store_error("CAPABILITY_UNAVAILABLE", "the dataset is not ready")
            compiled = compile_plan(plan, Dataset.model_validate(row["record"]), snapshot_id)
            return result_of(compiled, summarize(self._db, conn, compiled), target.model_copy(update={"range": None}))
