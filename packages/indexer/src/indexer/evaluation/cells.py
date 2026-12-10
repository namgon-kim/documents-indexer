"""The cells of a hit's table, for the evidence that names a cell (`location.CellReader`).

The cells are the source table's, read the way the tools read them (`DatasetAccess.cells`): from the element when it
keeps every cell, else from its dataset's cells layer; a table without a dataset from its own grid. A position is
the cell's start in table coordinates (row 0 = the table's first row). What a hit is allowed to show was settled by
the executor for the whole element (its check items cover every cell), so this reads no more than was provided.
"""
from collections.abc import Mapping
from typing import Any

from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableExtension
from indexer.contract.values import ElementRef
from indexer.datasets.access import DatasetAccess
from indexer.store.model.interface import ModelStore


class ElementCells:
    def __init__(self, models: ModelStore, datasets: DatasetAccess):
        self.models, self.datasets = models, datasets
        self._elements: dict[tuple[str, int, str], Element | None] = {}

    def _element(self, ref: Mapping[str, Any]) -> Element | None:
        key = (ref["document_id"], ref["generation"], ref["element_id"])
        if key not in self._elements:
            self._elements[key] = self.models.get_element(*key)
        return self._elements[key]

    def __call__(self, hit: Mapping[str, Any], row: int | None, column: int | None) -> dict[tuple[int, int], str]:
        """The cells of the hit's element starting in `row` and `column` (None: any); none when it is no table."""
        element = self._element(hit["element_ref"])
        if element is None or element.element_type != ElementType.TABLE or element.extension is None:
            return {}
        dataset = self.datasets.dataset(element)
        if dataset is not None:
            return dict(self.datasets.cells(ElementRef.model_validate(hit["element_ref"]), element, dataset,
                                            rows=None if row is None else (row, row),
                                            columns=None if column is None else (column, column)))
        extension = TableExtension.model_validate(element.extension.data)
        return {(cell.row, cell.col): cell.value.raw or "" for cell in extension.cells
                if (row is None or cell.row == row) and (column is None or cell.col == column)}
