"""What a model reads of the tables of a generation — the document overview and the document security assessment
(contract 2.10, 3.13 #51): each table's header rows and its first `DOCUMENT_TABLE_ROWS` data rows in the table
structure (`security.elements.table_rows`: every cell at its
position, with the column headers and the merged cells that apply to its row, its shown text and, when it differs,
its stored value), then — when the table has more — an ellipsis with the count of the rows left out. Never the
search summary of a large table, which says what the table is shaped like but not what it holds.

The cells are the source table's: a dataset table's, small or large, are read from its cells layer
(`DatasetAccess.leading_cells`: every cell with its spans and stored value), and its rows are counted there — never
from the SQL `records` layer, whose records are not the table's rows; a table without a dataset has its element's
cells. Only rows read whole are shown: a row a read limit cut is left out with the rest. Where the rows left out
start, how many there are and the table's last row come from the source read too, never from where the cells read
happen to lie. A dataset table whose rows cannot be read gets no preview (`unread`): it is neither summarized from
its search summary nor judged, and the assessment records it unassessed.
"""
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableExtension
from indexer.datasets.access import shared_access
from indexer.observability import log_event
from indexer.security.elements import TableCell, element_cells, table_rows

LOG = logging.getLogger(__name__)

DOCUMENT_TABLE_ROWS = 50


@dataclass(frozen=True)
class TablePreview:
    text: str
    shown_rows: int  # data rows shown
    omitted_rows: int  # data rows left out (the ellipsis)
    first_omitted_row: int | None  # the first data row left out: set whenever rows are left out
    last_row: int  # the table's last source row
    rows: tuple[str, ...]  # `text` by table row, the ellipsis with the last one

    def __post_init__(self):
        if self.omitted_rows and (self.first_omitted_row is None or self.first_omitted_row > self.last_row):
            raise ValueError("rows left out without the source row they start at")


@dataclass(frozen=True)
class TablePreviews:
    previews: dict[str, TablePreview] = field(default_factory=dict)
    unread: tuple[str, ...] = ()  # dataset tables whose rows could not be read

    def texts(self) -> dict[str, str]:
        """By element id: the text a model reads of each table ("" for an unread one)."""
        return {**{element_id: "" for element_id in self.unread},
                **{element_id: preview.text for element_id, preview in self.previews.items()}}


def preview(cells: Sequence[TableCell], *, data_rows: int, first_omitted: int | None,
            last_row: int) -> TablePreview | None:
    """The preview of one table (module doc) from what its source says: `cells`, the header cells and the data
    rows to show, each read whole; `data_rows`, the table's data rows in all; `first_omitted`, the first data row
    not shown (None when every one is); `last_row`, its last row. Nothing is inferred from the cells' positions:
    the rows left out start where the source says. None for a table without cells."""
    if not cells:
        return None
    shown = sorted({cell.row for cell in cells if not cell.header and (first_omitted is None or cell.row < first_omitted)})
    kept = sorted((cell for cell in cells if first_omitted is None or cell.row < first_omitted),
                  key=lambda cell: (cell.row, cell.col))
    omitted = data_rows - len(shown)
    rows = [row for row in table_rows(kept) if row]
    if omitted:  # the mark of the rows left out is no row of its own
        mark = f"… ({omitted}행 생략)"
        rows[-1:] = ["\n".join([*rows[-1:], mark])]
    return TablePreview("\n".join(rows), len(shown), omitted, first_omitted if omitted else None, last_row,
                        tuple(rows))


def _element_preview(cells: Sequence[TableCell]) -> TablePreview | None:
    """A table whose element holds every cell: the source facts are its cells."""
    if not cells:
        return None
    rows = sorted({cell.row for cell in cells if not cell.header})
    first_omitted = rows[DOCUMENT_TABLE_ROWS] if len(rows) > DOCUMENT_TABLE_ROWS else None
    return preview(cells, data_rows=len(rows), first_omitted=first_omitted,
                   last_row=max(cell.row + cell.row_span - 1 for cell in cells))


def _source_cells(leading) -> list[TableCell]:
    return [TableCell(int(row), int(col), max(1, int(row_span or 1)), max(1, int(col_span or 1)), text or "",
                      None if raw is None or raw == (text or "") else str(raw), bool(header))
            for row, col, row_span, col_span, text, raw, header in leading.cells]


def table_previews(stores, elements: Sequence[Element]) -> TablePreviews:
    previews, unread = {}, []
    access = None
    for element in elements:
        if element.element_type != ElementType.TABLE or element.extension is None:
            continue
        extension = TableExtension.model_validate(element.extension.data)
        if extension.representation != "dataset":
            found = _element_preview(element_cells(extension))
            if found is not None:
                previews[element.element_id] = found
            continue
        # a dataset table, whatever its size: the source cells of its cells layer (module doc)
        access = access or shared_access(stores)
        dataset = access.dataset(element) if access is not None else None
        leading = None
        if dataset is not None:
            try:
                leading = access.leading_cells(dataset, DOCUMENT_TABLE_ROWS)
            except Exception as error:  # noqa: BLE001 - the table is then unread, never summarized instead
                log_event(LOG, "the first rows of a table could not be read", logging.WARNING,
                          element_id=element.element_id, error_type=type(error).__name__,
                          error_code=getattr(error, "code", None))
        found = None if leading is None else preview(_source_cells(leading), data_rows=leading.data_rows,
                                                     first_omitted=leading.first_unread, last_row=leading.last_row)
        if found is None:
            unread.append(element.element_id)
        else:
            previews[element.element_id] = found
    return TablePreviews(previews, tuple(unread))
