from indexer.contract.common import DatasetId, DocumentId, Generation
from indexer.contract.datasets import DatasetGeneration, TableDataset
from indexer.store.base import Clock, MemoryDatabase, utc_now
from indexer.store.datasets.common import same_dataset
from indexer.store.errors import store_error

DATASETS = "dataset.datasets"
GENERATIONS = "dataset.generations"


class MemoryTableDatasetStore:
    def __init__(self, db: MemoryDatabase, models, *, clock: Clock = utc_now):
        self._db, self._models, self._clock = db, models, clock

    def register(self, dataset: TableDataset, fencing_token: int) -> bool:
        with self._db.transaction():
            self._models._preparing(dataset.document_id, dataset.generation, fencing_token)
            table = self._db.table(DATASETS)
            stored = table.get(dataset.dataset_id)
            if stored is not None and same_dataset(stored, dataset):
                return False
            table[dataset.dataset_id] = dataset.model_copy(update={"created_at": self._clock()})
            return True

    def record_generation(self, summary: DatasetGeneration, fencing_token: int) -> None:
        with self._db.transaction():
            self._models._preparing(summary.document_id, summary.generation, fencing_token)
            stamped = summary.model_copy(update={"verified_at": summary.verified_at or self._clock()})
            self._db.table(GENERATIONS)[summary.document_id, summary.generation] = stamped

    def get(self, dataset_id: DatasetId) -> TableDataset:
        found = self._db.table(DATASETS).get(dataset_id)
        if found is None:
            raise store_error("RESOURCE_NOT_FOUND", "dataset does not exist")
        return found

    def list_generation(self, document_id: DocumentId, generation: Generation) -> list[TableDataset]:
        return sorted((item for item in self._db.table(DATASETS).values()
                       if item.document_id == document_id and item.generation == generation),
                      key=lambda item: item.element_id)

    def generation(self, document_id: DocumentId, generation: Generation) -> DatasetGeneration | None:
        return self._db.table(GENERATIONS).get((document_id, generation))

    def delete_generation(self, document_id: DocumentId, generation: Generation) -> list[str]:
        with self._db.transaction():
            keys = []
            table = self._db.table(DATASETS)
            for dataset in self.list_generation(document_id, generation):
                keys += [file.object_key for file in dataset.files]
                del table[dataset.dataset_id]
            self._db.table(GENERATIONS).pop((document_id, generation), None)
            return keys

    def generations(self) -> list[tuple[str, int]]:
        return sorted({(item.document_id, item.generation) for item in self._db.table(DATASETS).values()})

    def delete_document(self, document_id) -> list[str]:
        with self._db.transaction():
            keys = []
            for generation in sorted({gen for doc, gen in self.generations() if doc == document_id}):
                keys += self.delete_generation(document_id, generation)
            for key in [key for key in self._db.table(GENERATIONS) if key[0] == document_id]:
                del self._db.table(GENERATIONS)[key]
            return keys

