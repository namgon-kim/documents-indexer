from indexer.contract.common import DatasetId, DocumentId, Generation
from indexer.contract.datasets import DatasetGeneration, TableDataset
from indexer.store.base import Clock, utc_now
from indexer.store.datasets.common import same_dataset
from indexer.store.db import jsonb
from indexer.store.errors import store_error


class PostgresTableDatasetStore:
    def __init__(self, db, models, *, clock: Clock = utc_now):
        self._db, self._models, self._clock = db, models, clock

    def register(self, dataset: TableDataset, fencing_token: int) -> bool:
        now = self._clock()
        record = dataset.model_copy(update={"created_at": now})
        with self._db.transaction() as conn:
            self._models._preparing(conn, dataset.document_id, dataset.generation, fencing_token)
            stored = self._db.one(conn, "SELECT record FROM {dataset}.datasets WHERE dataset_id = %s FOR UPDATE",
                                  (dataset.dataset_id,))
            if stored is not None:
                same_dataset(TableDataset.model_validate(stored["record"]), dataset)  # or DATASET_CONFLICT
                return False
            self._db.run(conn, """INSERT INTO {dataset}.datasets (dataset_id, document_id, generation, element_id,
                status, content_hash, record, created_at, ready_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                         (dataset.dataset_id, dataset.document_id, dataset.generation, dataset.element_id,
                          dataset.status, dataset.content_hash, jsonb(record.to_contract()), now,
                          now if dataset.status == "ready" else None))
            for file in dataset.files:
                self._db.run(conn, """INSERT INTO {dataset}.files (dataset_id, layer, object_key, sha256, bytes, rows)
                    VALUES (%s, %s, %s, %s, %s, %s)""", (dataset.dataset_id, file.layer, file.object_key,
                                                          file.sha256, file.bytes, file.rows))
            for column in dataset.columns:
                self._db.run(conn, """INSERT INTO {dataset}.columns (dataset_id, ordinal, physical_name, name,
                    sql_type, value_type, role, unit, record) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                             (dataset.dataset_id, column.ordinal, column.physical_name, column.name, column.sql_type,
                              column.value_type.value, column.role, column.unit, jsonb(column.to_contract())))
            return True

    def record_generation(self, summary: DatasetGeneration, fencing_token: int) -> None:
        with self._db.transaction() as conn:
            self._models._preparing(conn, summary.document_id, summary.generation, fencing_token)
            self._db.run(conn, """INSERT INTO {dataset}.generations (document_id, generation, table_count, ready_count,
                failed_count, verified_at) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (document_id, generation) DO UPDATE SET table_count = EXCLUDED.table_count,
                  ready_count = EXCLUDED.ready_count, failed_count = EXCLUDED.failed_count,
                  verified_at = EXCLUDED.verified_at""",
                         (summary.document_id, summary.generation, summary.table_count, summary.ready_count,
                          summary.failed_count, summary.verified_at or self._clock()))

    def get(self, dataset_id: DatasetId) -> TableDataset:
        with self._db.transaction() as conn:
            row = self._db.one(conn, "SELECT record FROM {dataset}.datasets WHERE dataset_id = %s", (dataset_id,))
        if row is None:
            raise store_error("RESOURCE_NOT_FOUND", "dataset does not exist")
        return TableDataset.model_validate(row["record"])

    def list_generation(self, document_id: DocumentId, generation: Generation) -> list[TableDataset]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT record FROM {dataset}.datasets WHERE document_id = %s
                AND generation = %s ORDER BY element_id""", (document_id, generation))
        return [TableDataset.model_validate(row["record"]) for row in rows]

    def generation(self, document_id: DocumentId, generation: Generation) -> DatasetGeneration | None:
        with self._db.transaction() as conn:
            row = self._db.one(conn, """SELECT document_id, generation, table_count, ready_count, failed_count,
                verified_at FROM {dataset}.generations WHERE document_id = %s AND generation = %s""",
                               (document_id, generation))
        return DatasetGeneration.model_validate(dict(row)) if row else None

    def delete_generation(self, document_id: DocumentId, generation: Generation) -> list[str]:
        with self._db.transaction() as conn:
            keys = [row["object_key"] for row in self._db.all(conn, """SELECT f.object_key FROM {dataset}.files f
                JOIN {dataset}.datasets d ON d.dataset_id = f.dataset_id
                WHERE d.document_id = %s AND d.generation = %s""", (document_id, generation))]
            self._db.run(conn, "DELETE FROM {dataset}.datasets WHERE document_id = %s AND generation = %s",
                         (document_id, generation))
            self._db.run(conn, "DELETE FROM {dataset}.generations WHERE document_id = %s AND generation = %s",
                         (document_id, generation))
            return keys

    def generations(self) -> list[tuple[str, int]]:
        with self._db.transaction() as conn:
            rows = self._db.all(conn, """SELECT DISTINCT document_id, generation FROM {dataset}.datasets
                ORDER BY document_id, generation""")
        return [(row["document_id"], row["generation"]) for row in rows]

    def delete_document(self, document_id) -> list[str]:
        with self._db.transaction() as conn:
            keys = [row["object_key"] for row in self._db.all(conn, """SELECT f.object_key FROM {dataset}.files f
                JOIN {dataset}.datasets d ON d.dataset_id = f.dataset_id WHERE d.document_id = %s""",
                                                             (document_id,))]
            self._db.run(conn, "DELETE FROM {dataset}.datasets WHERE document_id = %s", (document_id,))
            self._db.run(conn, "DELETE FROM {dataset}.generations WHERE document_id = %s", (document_id,))
            return keys

