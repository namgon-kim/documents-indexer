"""`DatasetAccess`: whether an element holds every source cell is read from its cells, never from the SQL records."""
import pytest
from indexer.contract.model import Element
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import ElementRef, SourceLocation
from indexer.datasets.access import DatasetAccess, keeps_all_cells
from indexer.datasets.build import DatasetBuilder
from indexer.datasets.elements import dataset_element
from indexer.datasets.pool import QueryPool
from indexer.store.base import MemoryDatabase
from indexer.store.datasets.memory import MemoryTableDatasetStore
from indexer.store.objects.filesystem import FileSystemObjectStore
from indexer.tables.grid import grid_from_html

LOCATION = SourceLocation(document_id="d", source_unit_id="u", unit_kind=SourceUnitKind.PAGE, page_number=1)
PROVENANCE = {"origin": "source", "confidence": None}


class Models:
    def _preparing(self, *args):
        pass


def _html(rows: int) -> str:
    """Every body row has a merged cell: with this many of them the table has no readable structure (no records)."""
    body = "".join(f"<tr><td colspan='2'>사업{i} 세부</td><td>메모{i}</td></tr>" for i in range(rows))
    return f"<table><tr><th>구분</th><th>내용</th><th>비고</th></tr>{body}</table>"


def _cell(row, col, text, header, col_span=1):
    return {"row": row, "col": col, "row_span": 1, "col_span": col_span, "is_header": header,
            "value": {"raw": text, "value": text, "value_type": "text"}, "provenance": PROVENANCE,
            "quality_status": "accepted"}


def _built(tmp_path, rows: int):
    """The dataset built from the grid and the element a table of the extraction has before `dataset_element`."""
    objects = FileSystemObjectStore(tmp_path)
    catalog = MemoryTableDatasetStore(MemoryDatabase(), Models())
    grid = grid_from_html(_html(rows), origin="source")
    built = DatasetBuilder(objects, catalog).build("d", 1, "e1", LOCATION, grid, 1)
    cells = [_cell(0, 0, "구분", True), _cell(0, 1, "내용", True), _cell(0, 2, "비고", True)]
    for index in range(rows):
        cells += [_cell(index + 1, 0, f"사업{index} 세부", False, 2), _cell(index + 1, 2, f"메모{index}", False)]
    element = Element.model_validate({
        "element_id": "e1", "document_id": "d", "generation": 1, "element_type": "table", "parent_element_id": None,
        "order": 0, "text": "표", "source_locations": [LOCATION.model_dump(mode="json")], "region_ids": [],
        "provenance": PROVENANCE, "quality_status": "accepted",
        "extension": {"type": "table", "version": "1.0.0", "data": {
            "table_kind": "data", "traits": [], "table_complexity": 0, "row_count": rows + 1, "column_count": 3,
            "fragments": [{"source_unit_id": "u", "row_range": {"start_row": 0, "end_row": rows}}],
            "cells": cells, "axes": [], "sum_checks": [], "representation": "grid"}}})
    return objects, catalog, built, dataset_element(element, built, check_items=[])


def _ref():
    return ElementRef.model_validate({"document_id": "d", "generation": 1, "element_id": "e1",
                                      "element_type": "table"})


@pytest.mark.parametrize("rows, small", [(250, False), (20, True)])
def test_a_table_without_readable_structure_keeps_its_cells_where_its_size_says(tmp_path, rows, small):
    _, _, built, element = _built(tmp_path, rows)
    assert built.dataset.row_count == 0 and built.dataset.layout == "none"   # no records: only the cells layer
    assert built.small is small
    assert keeps_all_cells(element) is small


def test_exact_candidates_of_a_large_table_without_structure_come_from_its_cells_layer(tmp_path):
    objects, catalog, built, element = _built(tmp_path, 250)
    access = DatasetAccess(catalog, objects, QueryPool(1))
    try:
        found = access.candidates(_ref(), element, built.dataset, ["메모200"])
        assert found == {(201, 2): "메모200"}
        assert access.cells(_ref(), element, built.dataset, rows=(201, 201))[(201, 2)] == "메모200"
    finally:
        access.close()


def _from_grid(tmp_path, html: str):
    """A dataset and its element made like the extraction: the element keeps the header cells the source marks."""
    objects = FileSystemObjectStore(tmp_path)
    catalog = MemoryTableDatasetStore(MemoryDatabase(), Models())
    grid = grid_from_html(html, origin="source")
    built = DatasetBuilder(objects, catalog).build("d", 1, "e1", LOCATION, grid, 1)
    cells = [_cell(cell.row, cell.col, cell.text, bool(cell.header)) for cell in grid.cells]
    element = Element.model_validate({
        "element_id": "e1", "document_id": "d", "generation": 1, "element_type": "table", "parent_element_id": None,
        "order": 0, "text": "표", "source_locations": [LOCATION.model_dump(mode="json")], "region_ids": [],
        "provenance": PROVENANCE, "quality_status": "accepted",
        "extension": {"type": "table", "version": "1.0.0", "data": {
            "table_kind": "data", "traits": [], "table_complexity": 0, "row_count": grid.rows,
            "column_count": grid.cols,
            "fragments": [{"source_unit_id": "u", "row_range": {"start_row": 0, "end_row": grid.rows - 1}}],
            "cells": cells, "axes": [], "sum_checks": [], "representation": "grid"}}})
    return objects, catalog, built, dataset_element(element, built, check_items=[])


def test_a_header_the_structure_analysis_found_is_read_from_the_cells_layer(tmp_path):
    """The source marks no header (`<td>` only); the analysis infers row 0, so the element keeps no header cell
    and the cells layer marks row 0 `header`: reading a range must still give it."""
    html = "<table><tr><td>분류명</td><td>수량(개)</td></tr>" + "".join(
        f"<tr><td>품목{i}</td><td>{i}</td></tr>" for i in range(250)) + "</table>"
    objects, catalog, built, element = _from_grid(tmp_path, html)
    assert built.dataset.header_source == "inferred" and not built.small
    access = DatasetAccess(catalog, objects, QueryPool(1))
    try:
        assert access.cells(_ref(), element, built.dataset, rows=(0, 1)) == {
            (0, 0): "분류명", (0, 1): "수량(개)", (1, 0): "품목0", (1, 1): "0"}
    finally:
        access.close()


def test_candidates_beyond_the_limit_are_cut_not_silently_truncated(tmp_path):
    from indexer.datasets.access import MAX_CELLS, CandidatesCut
    html = "<table><tr><th>구분</th></tr>" + "".join("<tr><td>동일값</td></tr>" for _ in range(MAX_CELLS + 1)) + "</table>"
    objects, catalog, built, element = _from_grid(tmp_path, html)
    access = DatasetAccess(catalog, objects, QueryPool(1))
    try:
        with pytest.raises(CandidatesCut):
            access.candidates(_ref(), element, built.dataset, ["동일값"])
    finally:
        access.close()
