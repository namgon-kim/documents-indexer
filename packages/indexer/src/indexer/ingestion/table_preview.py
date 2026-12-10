"""The table previews of a generation (`tables.preview`, contract 2.10 and 3.13 #51) for the document overview and the
document security assessment: an element's own cells, or — a large dataset table whose element keeps only its
header — its first rows read from the dataset's cells layer.

A dataset table whose rows cannot be read gets no preview (`unread`): its content is neither summarized from the
search summary nor judged, and the assessment records it as unassessed.
"""
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableExtension
from indexer.contract.values import ElementRef
from indexer.datasets.access import keeps_all_cells, shared_access
from indexer.tables.preview import DOCUMENT_TABLE_ROWS, TablePreview, element_cell_texts, table_preview

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class TablePreviews:
    previews: dict[str, TablePreview] = field(default_factory=dict)
    unread: tuple[str, ...] = ()  # dataset tables whose rows could not be read

    def texts(self) -> dict[str, str]:
        """By element id: the text a model reads of each table ("" for an unread one)."""
        return {**{element_id: "" for element_id in self.unread},
                **{element_id: preview.text for element_id, preview in self.previews.items()}}


def table_previews(stores, elements: Sequence[Element]) -> TablePreviews:
    previews, unread = {}, []
    access = None
    for element in elements:
        if element.element_type != ElementType.TABLE or element.extension is None:
            continue
        extension = TableExtension.model_validate(element.extension.data)
        if extension.representation == "dataset":
            access = access or shared_access(stores)
            dataset = access.dataset(element) if access is not None else None
            if dataset is None:
                unread.append(element.element_id)
                continue
            if not keeps_all_cells(element, dataset):
                ref = ElementRef(document_id=element.document_id, generation=element.generation,
                                 element_id=element.element_id, element_type=element.element_type)
                try:
                    cells, headers = access.leading_cells(ref, element, dataset, DOCUMENT_TABLE_ROWS)
                except Exception as error:  # noqa: BLE001 - the table is then unread, never summarized instead
                    LOG.warning("table %s: its first rows could not be read (%s)", element.element_id,
                                type(error).__name__)
                    unread.append(element.element_id)
                    continue
                preview = table_preview(extension, cells, data_rows=dataset.row_count, headers=headers)
                if preview is None:
                    unread.append(element.element_id)
                else:
                    previews[element.element_id] = preview
                continue
        preview = table_preview(extension, element_cell_texts(extension))
        if preview is not None:
            previews[element.element_id] = preview
    return TablePreviews(previews, tuple(unread))
