"""What a model reads of the tables of a generation — the document overview and the document security assessment
(contract 2.10, 3.13 #51): each table's header rows and its first `DOCUMENT_TABLE_ROWS` data rows in the table
structure the security assessment reads a table block in (`security.elements.judgment_units`: every cell at its
position, with the column headers and the merged cells that apply to its row, its shown text and, when it differs,
its stored value), then — when the table has more — an ellipsis with the count of the rows left out. Never the
search summary of a large table, which says what the table is shaped like but not what it holds.

The cells are an element's own (a table that keeps all its cells) or, a large dataset table whose element keeps
none of its rows, the ones its cells layer holds (`DatasetAccess.leading_cells`). Only rows read whole are shown and
counted: a row a read limit cut is left out with the rest. A dataset table whose rows cannot be read gets no preview
(`unread`): it is neither summarized from its search summary nor judged, and the assessment records it unassessed.
"""
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableExtension
from indexer.datasets.access import keeps_all_cells, shared_access
from indexer.security.elements import TableCell, element_cells, judgment_units

LOG = logging.getLogger(__name__)

DOCUMENT_TABLE_ROWS = 50


@dataclass(frozen=True)
class TablePreview:
    text: str
    shown_rows: int  # data rows shown
    omitted_rows: int  # data rows left out (the ellipsis)
    first_omitted_row: int | None  # the first table row left out, when any
    last_row: int  # the table's last row


@dataclass(frozen=True)
class TablePreviews:
    previews: dict[str, TablePreview] = field(default_factory=dict)
    unread: tuple[str, ...] = ()  # dataset tables whose rows could not be read

    def texts(self) -> dict[str, str]:
        """By element id: the text a model reads of each table ("" for an unread one)."""
        return {**{element_id: "" for element_id in self.unread},
                **{element_id: preview.text for element_id, preview in self.previews.items()}}


def _data_rows(cells: Sequence[TableCell]) -> list[int]:
    """The rows holding a value (a row of header cells only heads the rows below it)."""
    return sorted({cell.row for cell in cells if not cell.header})


def preview(cells: Sequence[TableCell], *, total: int | None = None, through: int | None = None,
            last_row: int = 0) -> TablePreview | None:
    """The preview of one table from its cells (module doc): `total` data rows in all (when `cells` hold only some
    of them), `through` the last data row read whole (a read limit cut the rest)."""
    rows = _data_rows(cells)
    readable = [row for row in rows if through is None or row <= through]
    shown = readable[:DOCUMENT_TABLE_ROWS]
    if not cells or (rows and not shown and through is not None):
        return None
    end = shown[-1] if shown else max(cell.row for cell in cells)
    kept = sorted((cell for cell in cells if cell.row <= end and (cell.header or cell.row in shown)),
                  key=lambda cell: (cell.row, cell.col))
    omitted = max(total if total is not None else len(rows), len(rows)) - len(shown)
    first_omitted = None
    if omitted:
        later = [row for row in rows if row > end]
        first_omitted = later[0] if later else end + 1
    lines = judgment_units({"cells": [list(cell) for cell in kept]})
    if omitted:
        lines.append(f"… ({omitted}행 생략)")
    return TablePreview("\n".join(line for line in lines if line), len(shown), omitted, first_omitted,
                        max(last_row, max(cell.row for cell in cells)))


def table_previews(stores, elements: Sequence[Element]) -> TablePreviews:
    previews, unread = {}, []
    access = None
    for element in elements:
        if element.element_type != ElementType.TABLE or element.extension is None:
            continue
        extension = TableExtension.model_validate(element.extension.data)
        last_row = max(extension.row_count - 1, 0)
        if extension.representation == "dataset":
            access = access or shared_access(stores)
            dataset = access.dataset(element) if access is not None else None
            if dataset is None:
                unread.append(element.element_id)
                continue
            if not keeps_all_cells(element, dataset):
                try:
                    leading = access.leading_cells(dataset, DOCUMENT_TABLE_ROWS)
                except Exception as error:  # noqa: BLE001 - the table is then unread, never summarized instead
                    LOG.warning("table %s: its first rows could not be read (%s)", element.element_id,
                                type(error).__name__)
                    leading = None
                found = None if leading is None else preview(
                    [TableCell(int(row), int(col), max(1, int(row_span or 1)), max(1, int(col_span or 1)),
                               text or "", None if raw is None or raw == (text or "") else str(raw), bool(header))
                     for row, col, row_span, col_span, text, raw, header in leading.cells],
                    total=dataset.row_count, through=leading.through, last_row=last_row)
                if found is None:
                    unread.append(element.element_id)
                else:
                    previews[element.element_id] = found
                continue
        found = preview(element_cells(extension), last_row=last_row)
        if found is not None:
            previews[element.element_id] = found
    return TablePreviews(previews, tuple(unread))
