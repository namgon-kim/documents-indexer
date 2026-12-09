"""The check items of the document model: what an assessment covers and what a provision check asks (contract
3.13 판별 여부와 재사용, 4.9 공통 제공 전 판별; #61).

Every path builds its items here, so the same content at the same place is the same item: the upload assessment
(over a model built from the locally read content), the extraction assessment (over the generation it publishes)
and every provision check (search hits, read views, relations, query results, table cards, citations, the
document API). What is provided is an element of the document model, so an item is made from an element:

- an element other than a table: one `body_text` item of its text (none when the text is empty);
- a table: `table_value` items of its cells in row parts (`table_part_items`): rows in order, a part holding at
  most `TABLE_PART_CHARS` of cell values, so the same cells always give the same parts;
- a dataset table: the element keeps only some of its cells, so its items are the ones recorded with it when its
  dataset was built (`TableExtension.check_items`, hashes only). They cover every row and every part of a table
  merged across pages; whatever is derived from the table (a query result, a card's values, a range of cells, its
  summary text) depends on that content and is checked by these items, never by an item of its own.

The range of an item is the element's first location (`source_range_key` leaves out fields without a value).
A source unit's label (an XLSX sheet name, an HWP/HWPX section label) is content too (`unit_label_item`).
"""
from collections.abc import Iterable, Sequence
from itertools import groupby

from indexer.contract.enums import ElementType
from indexer.contract.model import Element, TableCheckItem, TableExtension
from indexer.contract.regions import SourceUnit
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import ElementRange, RowRange, SourceLocation, SourceRange
from indexer.security.items import AssessmentItem, assessment_value, make_item

# Cell values (with their addresses) one row part holds at most: rows are never split, so a longer row is a part
# of its own. Sized so that a part is one readable unit of a table for the assessment model.
TABLE_PART_CHARS = 6_000

Cells = Iterable[tuple[int, int, str]]  # (row, col, value) in row order


def location_range(location: SourceLocation) -> SourceRange:
    return SourceRange(document_id=location.document_id, source_unit_ids=[location.source_unit_id],
                       source_locations=[location])


def table_part_items(location: SourceLocation, cells: Cells) -> list[AssessmentItem]:
    """`table_value` items of `cells` in row parts (module doc), each with its content and its rows as its part
    (`element_range`): the parts of one table are separate targets (#61 review R02). `cells` come in row order
    (a row's cells in any order), so a streamed sheet is read once without holding its rows twice."""
    source_range = location_range(location)
    parts: list[tuple[int, int, list[tuple[str, str]]]] = []
    size = 0
    for row, row_cells in groupby(cells, key=lambda cell: cell[0]):
        values = [(f"{row},{col}", value or "") for _, col, value in sorted(row_cells, key=lambda cell: cell[1])]
        length = sum(len(address) + len(value) for address, value in values)
        if parts and size + length <= TABLE_PART_CHARS:
            first, _, part = parts[-1]
            parts[-1] = (first, row, part + values)
            size += length
        else:
            parts.append((row, row, values))
            size = length
    return [make_item(source_range, EvidenceKind.TABLE_VALUE, assessment_value(EvidenceKind.TABLE_VALUE, cells=part),
                      element_range=rows_range(first, last)) for first, last, part in parts]


def rows_range(first: int, last: int) -> ElementRange:
    return ElementRange(kind="row_range", row_range=RowRange(start_row=first, end_row=last))


def table_check_items(items: Sequence[AssessmentItem]) -> list[TableCheckItem]:
    """What a dataset table records of its items (`TableExtension.check_items`)."""
    return [TableCheckItem(source_location=item.source_range.source_locations[0], evidence_kind=item.evidence_kind,
                           content_hash=item.content_hash, element_range=item.element_range) for item in items]


def caption_item(location: SourceLocation, caption: str) -> AssessmentItem:
    """The item of a dataset table's caption (shown with its summary, its cards and query results): it may come
    from outside the table's cells (an XLSX title cell, a caption element), so it is checked as text of its own."""
    return make_item(location_range(location), EvidenceKind.BODY_TEXT,
                     assessment_value(EvidenceKind.BODY_TEXT, text=caption))


def element_cells(extension: TableExtension) -> list[tuple[int, int, str]]:
    """An element's cells in row order (the input of `table_part_items`)."""
    return sorted((cell.row, cell.col, cell.value.raw or "") for cell in extension.cells)


def element_check_items(element: Element) -> list[AssessmentItem]:
    """The check items of a whole element (module doc)."""
    location = element.source_locations[0]
    if element.element_type == ElementType.TABLE and element.extension is not None:
        extension = TableExtension.model_validate(element.extension.data)
        if extension.representation == "dataset":
            return [AssessmentItem(location_range(item.source_location), item.evidence_kind, item.content_hash,
                                   element_range=item.element_range) for item in extension.check_items or ()]
        if extension.cells:
            return table_part_items(location, element_cells(extension))
    if not element.text:
        return []
    return [make_item(location_range(location), EvidenceKind.BODY_TEXT,
                      assessment_value(EvidenceKind.BODY_TEXT, text=element.text))]


def generated_text_item(anchor: Element, text: str) -> AssessmentItem:
    """The item of a text generated from the document (a section summary, the document overview: contract 5.1),
    by the source units of the element it is anchored at. Assessed when its publication is made (`publish`)."""
    units = sorted({location.source_unit_id for location in anchor.source_locations})
    return make_item(SourceRange(document_id=anchor.document_id, source_unit_ids=units), EvidenceKind.BODY_TEXT,
                     assessment_value(EvidenceKind.BODY_TEXT, text=text))


def unit_label_item(unit: SourceUnit) -> AssessmentItem | None:
    """The item of a unit's label when it is not just its number (structural identifiers are not content)."""
    if not unit.label or unit.label == str(unit.ordinal):
        return None
    return make_item(SourceRange(document_id=unit.document_id, source_unit_ids=[unit.source_unit_id]),
                     EvidenceKind.BODY_TEXT, assessment_value(EvidenceKind.BODY_TEXT, text=unit.label))
