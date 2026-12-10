"""A table as a model reads it for the document overview and the document security assessment (contract 2.10,
3.13 #51): its header rows and its first `DOCUMENT_TABLE_ROWS` data rows with their real cell values, then — when
the table has more — an ellipsis with the count of the rows left out. Never the search summary of a large table
(row and column counts, column names and types, sample values), which says what the table is shaped like but not
what it holds.

`table_preview(extension, cells, data_rows)`: `cells` are the table's cells by (row, column) as they are shown
(an element's own cells, or the cells a dataset's cells layer serves); `data_rows` is the count of data rows when
the cells hold only part of them (a large table's dataset). Which cells are headers is the element's marking, or
the cells layer's when the cells come from it.
"""
from collections.abc import Mapping
from dataclasses import dataclass

from indexer.contract.model import TableExtension

DOCUMENT_TABLE_ROWS = 50


@dataclass(frozen=True)
class TablePreview:
    text: str
    shown_rows: int  # data rows shown
    omitted_rows: int  # data rows left out (the ellipsis)
    first_omitted_row: int | None  # the first table row left out, when any
    last_row: int  # the table's last row


def _line(cells: Mapping[tuple[int, int], str], row: int) -> str:
    return " | ".join(" ".join(text.split()) for (at, _), text in sorted(cells.items()) if at == row)


def table_preview(extension: TableExtension, cells: Mapping[tuple[int, int], str],
                  data_rows: int | None = None, headers: set[tuple[int, int]] | None = None) -> TablePreview | None:
    """The preview of one table (module doc), or None when no cell is known. `headers`: the positions of the header
    cells when the cells come from elsewhere than the element (a dataset's cells layer), else the element's
    marking."""
    if not cells:
        return None
    if headers is None:
        headers = {(cell.row, cell.col) for cell in extension.cells if cell.is_header}
    rows = sorted({row for row, _ in cells})
    header_rows = [row for row in rows if all((row, col) in headers for at, col in cells if at == row)]
    body = [row for row in rows if row not in header_rows]
    shown = body[:DOCUMENT_TABLE_ROWS]
    total = max(data_rows if data_rows is not None else len(body), len(body))
    omitted = total - len(shown)
    last_row = max(extension.row_count - 1, rows[-1])
    first_omitted = None
    if omitted:
        first_omitted = body[len(shown)] if len(body) > len(shown) else (shown[-1] + 1 if shown else
                                                                           header_rows[-1] + 1)
    lines = [_line(cells, row) for row in [*header_rows, *shown]]
    if omitted:
        lines.append(f"… ({omitted}행 생략)")
    return TablePreview("\n".join(line for line in lines if line), len(shown), omitted, first_omitted,
                        last_row)


def element_cell_texts(extension: TableExtension) -> dict[tuple[int, int], str]:
    """An element's own cells as they are shown: the raw text, else the value."""
    found = {}
    for cell in extension.cells:
        value = cell.value
        found[(cell.row, cell.col)] = value.raw if value.raw is not None else (
            "" if value.value is None else str(value.value))
    return found
