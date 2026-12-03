"""Catalog of table datasets (design table-datasets §6.3, §10; contract 4.5 `DatasetStore`, rewritten).

Writes happen under the generation's lease (fencing token), like every other model write. `register` records a
ready dataset with its files and columns atomically; the same content again is a no-op and other content under
the same dataset id is `DATASET_CONFLICT`. `record_generation` closes the extraction of a generation's tables:
the publication of that generation checks it (`DatasetGeneration.complete`).
"""
from typing import Protocol

from indexer.contract.common import DatasetId, DocumentId, Generation
from indexer.contract.datasets import DatasetGeneration, TableDataset


class TableDatasetStore(Protocol):
    def register(self, dataset: TableDataset, fencing_token: int) -> bool:
        """Record a `ready` or `failed` dataset; False when the same content was already recorded."""

    def record_generation(self, summary: DatasetGeneration, fencing_token: int) -> None: ...

    def get(self, dataset_id: DatasetId) -> TableDataset:
        """`RESOURCE_NOT_FOUND` when absent."""

    def list_generation(self, document_id: DocumentId, generation: Generation) -> list[TableDataset]: ...

    def generation(self, document_id: DocumentId, generation: Generation) -> DatasetGeneration | None: ...

    def delete_generation(self, document_id: DocumentId, generation: Generation) -> list[str]:
        """Remove the catalog of one generation (cleanup, design §10.4); returns the object keys it held."""

    def generations(self) -> list[tuple[DocumentId, Generation]]:
        """Every (document, generation) that has datasets in the catalog."""

    def delete_document(self, document_id: DocumentId) -> list[str]:
        """Remove the catalog of every generation of the document (deletion, design §10.5); returns the object
        keys it held."""
