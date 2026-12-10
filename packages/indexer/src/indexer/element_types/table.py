"""Table bundle (contract 2.5.2) for grid tables from parser HTML.

Candidate data (`table_html/1`): `{ html: string, text?: string, page_split?: boolean }`. The grid comes from
the table markup (`html_content.grid_cells`). What the markup does not state is left out instead of guessed:

- Axes come only from header markup (`<th>`; column headers above the first data row or `scope=col`, row
  headers with `scope=row` or in the first column of data rows). They are `inferred` and stay unverified.
- `table_kind` and `traits` are rule-based readings of the grid (inferred, unverified). Only traits the markup
  shows are set: `merged_cells`, `multi_level_header`, `nested`, and `page_split` when the builder linked a
  continuation. Traits that need geometry or the page image (`borderless`, `rotated`, ...) are not detected.
- Cell values are typed conservatively (`cell_value`): plain numerals and percentages; units are never read
  from headers here, so numbers keep `unit_state = unconfirmed`. No sum checks are computed.
- Without a placeable grid the element keeps its text and has no extension.
"""
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import ClassVar

from indexer.contract.capabilities import CapabilityState, ElementCapabilities
from indexer.contract.enums import ElementType, TableKind, TableTrait, table_complexity
from indexer.contract.model import AxisNode, Cell, Element, TableExtension, TableFragment
from indexer.contract.regions import Candidate, CandidateSchema, Region
from indexer.contract.search import Representation
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import (
    CellRange,
    Origin,
    Provenance,
    QualityStatus,
    RowRange,
    TypedValue,
    UnitSource,
    ValueType,
)
from indexer.element_types.bundle import (
    WHOLE_REGION,
    BuildContext,
    Properties,
    capabilities_of,
    extension_of,
    make_element,
    operations,
    read_extension,
)
from indexer.element_types.html_content import (
    GridCell,
    clean,
    column_headers,
    first_table,
    grid_cells,
    readable,
)
from indexer.element_types.identity import ElementKey
from indexer.element_types.represent import RepresentContext, table_represent

# 1.1.0: a dataset table records its check items (`TableExtension.check_items`, #61); 1.2.0: each names its
# subject (`AssessmentSubject`, #61 review R02-1). Generations written with an earlier version are reprocessed
# (their dataset tables are not provided before).
VERSION = "1.2.0"
_NUMBER = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_PERCENT = re.compile(r"^([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*%$")
CONFIRMED = (QualityStatus.ACCEPTED, QualityStatus.USER_VERIFIED)


def cell_value(text: str, provenance: Provenance) -> TypedValue:
    """`TypedValue` of a cell's displayed text (1.6). Percentages become ratios once; numbers keep their unit
    unconfirmed because units in headers, captions or notes are not resolved here."""
    raw = text.strip()
    normalized = clean(raw)
    if not normalized:
        return TypedValue(raw=None, value=None, value_type=ValueType.EMPTY)
    if match := _PERCENT.match(normalized):
        try:
            ratio = Decimal(match.group(1).replace(",", "")) / 100
        except InvalidOperation:
            ratio = None
        if ratio is not None:
            return TypedValue(raw=raw, value=ratio, value_type=ValueType.PERCENT, unit="%", unit_state="confirmed",
                              unit_source=UnitSource(scope="cell", provenance=provenance),
                              normalized_text=normalized)
    if _NUMBER.match(normalized):
        number = Decimal(normalized.replace(",", ""))
        value_type = ValueType.DECIMAL if "." in normalized else ValueType.INTEGER
        return TypedValue(raw=raw, value=number, value_type=value_type, unit_state="unconfirmed",
                          normalized_text=normalized)
    return TypedValue(raw=raw, value=raw, value_type=ValueType.TEXT, normalized_text=normalized)


def _range(row: int, col: int, rows: int, cols: int) -> CellRange:
    return CellRange(start_row=row, start_col=col, end_row=row + rows - 1, end_col=col + cols - 1)


def _covers(outer: GridCell, inner: GridCell, *, columns: bool) -> bool:
    if columns:
        return outer.column <= inner.column and inner.column + inner.columns <= outer.column + outer.columns
    return outer.row <= inner.row and inner.row + inner.rows <= outer.row + outer.rows


def axes_from(cells: list[GridCell], row_count: int, column_count: int, provenance: Provenance) -> list[AxisNode]:
    """Column and row axis nodes from header markup only (`inferred`)."""
    first_data_row = min((cell.row for cell in cells if not cell.header), default=row_count)
    columns = column_headers(cells)
    column_ids = {id(cell) for cell in columns}
    rows = [cell for cell in cells if cell.header and cell.search_text and id(cell) not in column_ids
            and (cell.scope in {"row", "rowgroup"} or (not cell.scope and cell.row >= first_data_row
                                                        and cell.column == 0))]
    nodes: list[AxisNode] = []
    for orientation, headers in (("column", columns), ("row", rows)):
        is_column = orientation == "column"
        positions = sorted({cell.row if is_column else cell.column for cell in headers})
        for cell in headers:
            position = cell.row if is_column else cell.column
            level = positions.index(position)
            parents = [other for other in headers if (other.row if is_column else other.column) < position
                       and _covers(other, cell, columns=is_column)]
            parent = max(parents, key=lambda other: other.row if is_column else other.column, default=None)
            if is_column:
                start = first_data_row if first_data_row < row_count else cell.row
                span = CellRange(start_row=start, start_col=cell.column, end_row=row_count - 1,
                                 end_col=cell.column + cell.columns - 1)
            else:
                start = cell.column + cell.columns if cell.column + cell.columns < column_count else cell.column
                span = CellRange(start_row=cell.row, start_col=start, end_row=cell.row + cell.rows - 1,
                                 end_col=column_count - 1)
            nodes.append(AxisNode(
                axis_node_id=f"{orientation[0]}{cell.row}.{cell.column}", orientation=orientation, level=level,
                label=cell.search_text,
                parent_axis_node_id=f"{orientation[0]}{parent.row}.{parent.column}" if parent else None,
                header_cells=_range(cell.row, cell.column, cell.rows, cell.columns), span=span, is_total=False,
                provenance=provenance.model_copy(update={"origin": Origin.INFERRED, "confidence": None})))
    return nodes


def table_kind(axes: list[AxisNode], column_count: int) -> TableKind:
    """Rule-based reading of the axes: both axes → cross tab; two columns labelled by row headers only →
    key-value; otherwise data. Not verified (the property stays in the region's unverified list)."""
    has_columns = any(axis.orientation == "column" for axis in axes)
    has_rows = any(axis.orientation == "row" for axis in axes)
    if has_columns and has_rows:
        return TableKind.CROSS_TAB
    if has_rows and column_count == 2:
        return TableKind.KEY_VALUE
    return TableKind.DATA


def serialize_rows(cells: list[GridCell]) -> str:
    """Element text of a table: one line per grid row, cells at their top-left position joined by ` | `."""
    rows: dict[int, list[GridCell]] = {}
    for cell in cells:
        rows.setdefault(cell.row, []).append(cell)
    return "\n".join(" | ".join(cell.search_text for cell in sorted(rows[row], key=lambda c: c.column))
                     for row in sorted(rows))


class TableBundle:
    element_type = ElementType.TABLE
    extension_version = VERSION
    candidate_schema = CandidateSchema(name="table_html", version="1")
    evidence_properties: ClassVar[Mapping[EvidenceKind, tuple[str, ...]]] = {EvidenceKind.TABLE_VALUE: ("cell_values",),
                           EvidenceKind.TABLE_STRUCTURE: ("grid", "axes", "table_kind", "traits")}

    def identify(self, candidate: Candidate, region: Region) -> list[ElementKey]:
        return [ElementKey(region.region_key, ElementType.TABLE, WHOLE_REGION)]

    @staticmethod
    def _grid(candidate: Candidate):
        table = first_table(candidate.data.get("html") or "")
        cells = grid_cells(table) if table is not None else []
        return table, cells

    def build_elements(self, candidate: Candidate, region: Region, context: BuildContext) -> list[Element]:
        table, cells = self._grid(candidate)
        if not cells:
            text = readable(table) if table is not None else (candidate.data.get("text") or "")
            return [make_element(context, 0, ElementType.TABLE, text.strip(), region=region)]
        row_count = max(cell.row + cell.rows for cell in cells)
        column_count = max(cell.column + cell.columns for cell in cells)
        axes = axes_from(cells, row_count, column_count, context.provenance)
        traits = []
        if any(cell.rows > 1 or cell.columns > 1 for cell in cells):
            traits.append(TableTrait.MERGED_CELLS)
        if len({axis.level for axis in axes if axis.orientation == "column"}) > 1:
            traits.append(TableTrait.MULTI_LEVEL_HEADER)
        if candidate.data.get("page_split"):
            traits.append(TableTrait.PAGE_SPLIT)
        if table.find("table") is not None:
            traits.append(TableTrait.NESTED)
        fragment = {"source_unit_id": region.source_unit_id,
                    "row_range": RowRange(start_row=0, end_row=row_count - 1)}
        if region.bbox is not None:
            fragment["bbox"] = region.bbox
        extension = TableExtension(
            table_kind=table_kind(axes, column_count), traits=traits, table_complexity=table_complexity(traits),
            row_count=row_count, column_count=column_count,
            **({"caption_element_id": context.related["caption"]} if "caption" in context.related else {}),
            fragments=[TableFragment(**fragment)],
            cells=[Cell(row=cell.row, col=cell.column, row_span=cell.rows, col_span=cell.columns,
                        value=cell_value(cell.text, context.provenance), is_header=cell.header,
                        provenance=context.provenance, quality_status=context.quality_status) for cell in cells],
            axes=axes, sum_checks=[], representation="grid")
        return [make_element(context, 0, ElementType.TABLE, serialize_rows(cells), region=region,
                             extension=extension_of(ElementType.TABLE, VERSION, extension))]

    def properties(self, candidate: Candidate) -> Properties:
        table, cells = self._grid(candidate)
        if not cells:
            text = readable(table) if table is not None else (candidate.data.get("text") or "")
            return Properties(("text",) if text.strip() else ())
        produced = ["text", "cell_values", "grid", "table_kind", "traits"]
        row_count = max(cell.row + cell.rows for cell in cells)
        column_count = max(cell.column + cell.columns for cell in cells)
        if axes_from(cells, row_count, column_count, Provenance(origin=Origin.PARSER, confidence=None)):
            produced.append("axes")
        return Properties(tuple(produced), tuple(name for name in ("axes", "table_kind", "traits")
                                                 if name in produced))

    def evidence_kinds(self) -> list[EvidenceKind]:
        return list(self.evidence_properties)

    def extension(self, element: Element) -> TableExtension | None:
        return read_extension(element, TableExtension, lambda version: version.split(".")[0] == "1")

    def capabilities(self, element: Element) -> ElementCapabilities:
        """Rows can be enumerated from the grid (limited while the grid is not verified). Structured query
        operations on grid tables need the table row/column execution (plan P-17), not provided yet."""
        extension = self.extension(element)
        if extension is not None and extension.representation == "dataset":
            # Structured queries run on the dataset (SQL over its views, 6.5; design table-datasets §7).
            reasons = [] if element.quality_status in CONFIRMED else ["dataset_unverified"]
            if extension.dataset_structure == "inferred":
                reasons.append("structure_inferred")  # header and totals read by rule (design table-datasets §9.4)
            elif extension.dataset_structure == "unresolved":
                reasons.append("structure_unresolved")  # only the source cells can be queried
            state = (CapabilityState.LIMITED, reasons) if reasons else CapabilityState.AVAILABLE
            return capabilities_of(element, operations(
                exact_lookup=state, filter=state, sort=state, aggregate=state, enumerate=state, range_scan=state))
        if extension is None or not extension.cells:
            return capabilities_of(element, operations())
        enumerate_state = (CapabilityState.AVAILABLE if element.quality_status in CONFIRMED
                           else (CapabilityState.LIMITED, ["grid_unverified"]))
        not_provided = {name: CapabilityState.UNAVAILABLE
                        for name in ("exact_lookup", "filter", "sort", "aggregate", "compare", "range_scan")}
        return capabilities_of(element, operations(enumerate=enumerate_state, **not_provided))

    def represent(self, element: Element, context: RepresentContext) -> list[Representation]:
        return table_represent(element, self.extension(element), context)
