"""Building a table's dataset (design §6.4, §10.3).

For each table element of a new generation, under the generation lease: analyze the grid, build the layers,
write both Parquet files to a work directory, upload them under
`documents/<doc>/datasets/<generation>/<dataset_id>/<layer>.parquet`, check them against their footers and
record the dataset in the catalog. A table whose dataset cannot be built is recorded `failed` (its element keeps
its grid) and the document goes on; failures of the store (a lost lease) are not caught.

A streamed XLSX sheet (too large to hold as a grid) is read twice from the source: once to profile the columns,
once to write.

`cells` (optional) receives every cell of the cells layer as it is written — grid row, column, spans, shown text,
stored value and whether the table's structure marks it a header cell, in row order — so the check items of what the dataset stores are made in the same pass, never by
reading the source again (`security.elements.TableItems`; #61 review R03, R09). Its failures are not the table's:
they leave the build as they are.
"""
import json
import logging
import shutil
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from indexer.contract.base import canonical_hash
from indexer.contract.common import DocumentId, ElementId, Generation
from indexer.contract.datasets import (
    DatasetColumnInfo,
    DatasetFile,
    TableDataset,
    dataset_id_for,
)
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.values import SourceLocation, ValueType
from indexer.datasets.parquet import LayerFile, LayerWriter, footer_rows
from indexer.store.datasets.interface import TableDatasetStore
from indexer.store.errors import StoreError
from indexer.store.objects.interface import ObjectStore, local_file
from indexer.tables.grid import TableGrid
from indexer.tables.layers import (
    CELL_COLUMNS,
    CELL_NUM_PLACES,
    LAYERS_RULES_VERSION,
    SYSTEM_RECORD_COLUMNS,
    ColumnSpec,
    Profiler,
    build_layers,
    convert,
    search_key,
)
from indexer.tables.sources import xlsx_parsed
from indexer.tables.structure import STRUCTURE_RULES_VERSION, TableStructure, Unit, analyze, label, unit_of
from indexer.tables.values import Parsed

LOG = logging.getLogger("indexer.datasets.build")
RULES_VERSION = f"{STRUCTURE_RULES_VERSION}+{LAYERS_RULES_VERSION}"
SMALL_TABLE_ROWS = 200
SMALL_TABLE_CELLS = 5_000
_FAILED = "TABLE_DATASET_FAILED"

StreamRows = Iterator[tuple[int, bool, Mapping[int, Mapping[str, Any]]]]
# (grid row, column, row span, column span, shown text, stored value, header): `security.elements.TableItems.add`
CellSink = Callable[[int, int, int, int, str, str | None, bool], None]


class _SinkFailed(Exception):
    """A failure of the `cells` sink, carried through the table's own error handling unchanged."""


def _tapped(rows, sink: CellSink | None):
    """The cells-layer rows, each handed to `sink` (row, column, spans, text, raw, header) before it is written."""
    for row in rows:
        if sink is not None:
            try:
                sink(row[0], row[1], row[2], row[3], row[4], row[5], bool(row[_HEADER]))
            except Exception as error:
                raise _SinkFailed() from error
        yield row


@dataclass(frozen=True)
class StreamSource:
    """A streamed XLSX sheet or delimited file: one header row and data rows read from the source (`rows()` opens a
    pass). `header_row` 0: the source has no header row the system knows of — the columns get technical names
    (`열1`, `열2`...), every record is a data row, and the structure is `unresolved`, never `source`."""
    sheet: str
    header_row: int
    left: int
    right: int
    headers: Mapping[int, Mapping[str, Any]]
    row_count: int
    rows: Callable[[], AbstractContextManager[StreamRows]]
    caption: str | None = None


@dataclass(frozen=True)
class BuiltTable:
    dataset: TableDataset
    structure: TableStructure | None   # None for a streamed sheet
    small: bool
    grid_fragments: tuple = ()        # the parts of a table merged across pages (`tables.grid.GridFragment`)


def object_key(document_id: DocumentId, generation: Generation, dataset_id: str, layer: str) -> str:
    return f"documents/{document_id}/datasets/{generation}/{dataset_id}/{layer}.parquet"


def generation_prefix(document_id: DocumentId, generation: Generation) -> str:
    return f"documents/{document_id}/datasets/{generation}"


class DatasetBuilder:
    def __init__(self, objects: ObjectStore, store: TableDatasetStore, *, checkpoint: Callable[[], Any] | None = None):
        self.objects, self.store, self.checkpoint = objects, store, checkpoint

    def build(self, document_id: DocumentId, generation: Generation, element_id: ElementId,
              location: SourceLocation, source: TableGrid | StreamSource | Callable[[], TableGrid],
              fencing_token: int, cells: CellSink | None = None) -> BuiltTable:
        """`source`: the grid, a streamed sheet, or a function that makes the grid (its failure is this table's).
        `cells`: the sink of the cells written (module doc)."""
        dataset_id = dataset_id_for(document_id, generation, element_id)
        base = {"dataset_id": dataset_id, "document_id": document_id, "generation": generation,
                "element_id": element_id, "rules_version": RULES_VERSION, "source_location": location}
        workdir = Path(tempfile.mkdtemp(prefix="dataset-"))
        try:
            try:
                if not isinstance(source, (TableGrid, StreamSource)):
                    source = source()
                if isinstance(source, StreamSource):
                    built = self._stream(base, source, workdir, cells)
                else:
                    built = self._grid(base, source, workdir, cells)
                dataset = self._upload(built.dataset, workdir)
            except StoreError:
                raise
            except _SinkFailed as failure:
                raise failure.__cause__ from None
            except Exception as error:  # noqa: BLE001 - one table's failure must not fail the document
                LOG.warning("dataset of element %s (document %s) failed: %s", element_id, document_id,
                            type(error).__name__)
                failure = make_error("INTERNAL_ERROR", f"표 데이터셋을 만들지 못했습니다({type(error).__name__}).",
                                     category=ErrorCategory.INTERNAL).model_copy(update={"code": _FAILED})
                dataset = TableDataset(**base, status="failed", failure=failure)
                built = BuiltTable(dataset, None, False)
            self.store.register(dataset, fencing_token)
            parts = source.fragments if isinstance(source, TableGrid) and dataset.status == "ready" else ()
            return BuiltTable(dataset, built.structure, built.small, parts)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # --- grids ------------------------------------------------------------------------------------------------

    def _grid(self, base: dict, grid: TableGrid, workdir: Path, sink: CellSink | None = None) -> BuiltTable:
        structure = analyze(grid)
        layers = build_layers(grid, structure)
        ordered = sorted(layers.cells, key=lambda row: (row[0], row[1]))  # row order, as the sink reads them
        cells = _write(workdir / "cells.parquet", CELL_COLUMNS, _tapped(ordered, sink))
        files = {"cells": cells}
        if layers.layout != "none":
            files["records"] = _write(workdir / "records.parquet",
                                      [(column.physical, column.sql_type) for column in layers.columns],
                                      layers.records)
        # a table merged across pages is never small: its element holds the first part's cells only
        small = grid.rows <= SMALL_TABLE_ROWS and len(grid.cells) <= SMALL_TABLE_CELLS and not grid.fragments
        dataset = TableDataset(
            **base, status="ready", shape=structure.shape, layout=layers.layout, structure_state=structure.state,
            header_source=structure.header_source, caption=structure.caption,
            row_count=len(layers.records), column_count=len(layers.content_columns),
            content_hash=_content_hash(files), grid_rows=grid.rows, grid_cols=grid.cols,
            hidden_rows=sorted(set(structure.data_rows) & _hidden_rows(grid)),
            uncertain_total_rows=[row for row, kind in enumerate(structure.row_kinds) if kind == "uncertain_total"],
            formula_cells=sum(1 for cell in grid.cells if cell.formula_state == "cached"),
            note_marks=_note_marks(layers.cells),
            files=[_file_info(layer, file) for layer, file in files.items()],
            columns=_column_infos(layers.content_columns))
        return BuiltTable(dataset, structure, small)

    # --- streamed sheets --------------------------------------------------------------------------------------

    def _stream(self, base: dict, source: StreamSource, workdir: Path, sink: CellSink | None = None) -> BuiltTable:
        columns = list(range(source.left, source.right + 1))
        names = _unique([label(str((source.headers.get(col) or {}).get("display_text") or "")) or f"열{index + 1}"
                         for index, col in enumerate(columns)])
        units = [unit_of(name, scope="column_header") for name in names]
        drafts = [ColumnSpec(f"c{index}", names[index], "VARCHAR", "attribute", path=(names[index],),
                             src_cols=(index,)) for index in range(len(columns))]
        profiler = Profiler(len(columns))
        count = 0
        with source.rows() as rows:
            for _, _, cells in rows:
                profiler.add([_stream_value(cells.get(col)) for col in columns])
                count += 1
                if count % 50_000 == 0 and self.checkpoint:
                    self.checkpoint()
        if count != source.row_count:
            raise ValueError("the streamed sheet gave another row count than its scan")
        specs = profiler.finish(drafts, units)
        records = LayerWriter(workdir / "records.parquet",
                              [(spec.physical, spec.sql_type) for spec in (*SYSTEM_RECORD_COLUMNS, *specs)])
        cells_writer = LayerWriter(workdir / "cells.parquet", CELL_COLUMNS)
        cells_writer.write(_tapped(_stream_header_cells(source, columns), sink))
        hidden_rows, last_row, formulas = [], 0, 0
        with source.rows() as rows:
            for index, (sheet_row, hidden, cells) in enumerate(rows):
                grid_row = sheet_row - source.header_row if source.header_row else sheet_row - 1
                values = [_stream_value(cells.get(col)) for col in columns]
                records.write([(index, [grid_row], "data", hidden, "accepted",
                                *(convert(spec, value, text) for spec, (value, text) in zip(specs, values,
                                                                                         strict=True)))])
                cells_writer.write(_tapped(_stream_cells(source, columns, grid_row, hidden, cells, specs, units), sink))
                last_row = max(last_row, grid_row)
                formulas += sum(1 for record in cells.values() if record.get("formula") and
                                record.get("cache_status") != "missing")
                if hidden:
                    hidden_rows.append(grid_row)
                if (index + 1) % 50_000 == 0 and self.checkpoint:
                    self.checkpoint()
        files = {"cells": cells_writer.close(), "records": records.close()}
        dataset = TableDataset(
            **base, status="ready", shape="records", layout="records",
            structure_state="source" if source.header_row else "unresolved",
            header_source="source" if source.header_row else "none", caption=source.caption, row_count=count, column_count=len(specs),
            content_hash=_content_hash(files), grid_rows=last_row + 1, grid_cols=len(columns), hidden_rows=hidden_rows,
            formula_cells=formulas,
            files=[_file_info(layer, file) for layer, file in files.items()], columns=_column_infos(specs))
        return BuiltTable(dataset, None, False)

    # --- upload -----------------------------------------------------------------------------------------------

    def _upload(self, dataset: TableDataset, workdir: Path) -> TableDataset:
        files = []
        for info in dataset.files:
            key = object_key(dataset.document_id, dataset.generation, dataset.dataset_id, info.layer)
            with (workdir / f"{info.layer}.parquet").open("rb") as stream:
                self.objects.put(key, stream)
            with local_file(self.objects, key) as path:
                if footer_rows(path) != info.rows or path.stat().st_size != info.bytes:
                    raise ValueError("the stored dataset file does not match what was written")
            files.append(info.model_copy(update={"object_key": key}))
        return dataset.model_copy(update={"files": files})


def _write(path: Path, columns: Sequence[tuple[str, str]], rows) -> LayerFile:
    writer = LayerWriter(path, columns)
    try:
        writer.write(rows)
    except Exception:
        writer.abort()
        raise
    return writer.close()


def _file_info(layer: str, file: LayerFile) -> DatasetFile:
    return DatasetFile(layer=layer, object_key="", sha256=file.sha256, bytes=file.bytes, rows=file.rows)


def _content_hash(files: Mapping[str, LayerFile]) -> str:
    return canonical_hash({"rules": RULES_VERSION, **{layer: file.content_hash for layer, file in files.items()}})


def _hidden_rows(grid: TableGrid) -> set[int]:
    return set(grid.signals.hidden_rows) | {cell.row for cell in grid.cells if cell.hidden}


def _column_infos(specs: Sequence[ColumnSpec]) -> list[DatasetColumnInfo]:
    infos = []
    for ordinal, spec in enumerate(specs):
        infos.append(DatasetColumnInfo(
            ordinal=ordinal, physical_name=spec.physical, name=spec.name, header_path=list(spec.path),
            src_cols=list(spec.src_cols), sql_type=spec.sql_type, value_type=_value_type(spec.value_type),
            role=spec.role, kind=spec.kind, unit=spec.unit, scale=spec.unit_scale, unit_state=spec.unit_state,
            unit_scope=spec.unit_scope, mixed_units=spec.mixed_units, null_count=spec.null_count,
            unparsed_count=spec.unparsed_count, distinct_count=spec.distinct_count,
            top_values=list(spec.top_values), overflow=spec.overflow))
    return infos


def _value_type(name: str) -> ValueType:
    try:
        return ValueType(name)
    except ValueError:
        return ValueType.TEXT


def _unique(names: Sequence[str]) -> list[str]:
    seen: dict[str, int] = {}
    result = []
    for name in names:
        key = name.casefold()
        seen[key] = seen.get(key, 0) + 1
        result.append(name if seen[key] == 1 else f"{name} #{seen[key]}")
    return result


_NOTE, _HEADER = (next(index for index, (name, _) in enumerate(CELL_COLUMNS) if name == wanted)
                  for wanted in ("note", "header"))


def _note_marks(cells) -> list[str]:
    """The distinct footnote marks of the values of a table (its cells layer), kept on the dataset so a card or a
    result of a table without marks reads no cells for them. A streamed sheet's values carry none."""
    return sorted({row[_NOTE] for row in cells if row[_NOTE] and not row[_HEADER]})


def _stream_value(record: Mapping[str, Any] | None) -> tuple[Parsed, str]:
    if record is None or record.get("hidden_merged"):
        return Parsed("empty"), ""
    value, state = xlsx_parsed(record)
    return value, "" if state == "not_calculated" else str(record.get("display_text") or "")


def _stream_header_cells(source: StreamSource, columns: Sequence[int]) -> Iterator[tuple]:
    for index, col in enumerate(columns):
        record = source.headers.get(col)
        if record is None:
            continue
        text = str(record.get("display_text") or "")
        yield (0, index, 1, 1, text, None, "text", None, None, None, None, None, "not_applicable", None, True,
               False, "accepted", json.dumps({"sheet": source.sheet, "a1": record.get("address")}, ensure_ascii=False),
               None, None, search_key(text))


def _stream_cells(source: StreamSource, columns: Sequence[int], grid_row: int, hidden: bool,
                  cells: Mapping[int, Mapping[str, Any]], specs: Sequence[ColumnSpec],
                  units: Sequence[Unit | None]) -> Iterator[tuple]:
    for index, col in enumerate(columns):
        record = cells.get(col)
        if record is None or record.get("hidden_merged"):
            continue
        value, state = xlsx_parsed(record)
        number = value.value if value.is_number and isinstance(value.value, Decimal) else None
        if number is not None:
            number = number.quantize(Decimal(1).scaleb(-CELL_NUM_PLACES)) \
                if abs(number) < Decimal(10) ** (38 - CELL_NUM_PLACES) else None
        unit = units[index] if value.is_number and value.kind == "number" else None
        text = "" if state == "not_calculated" else str(record.get("display_text") or "")
        yield (grid_row, index, 1, 1, text,
               None if record.get("value") is None else str(record.get("value")), value.kind, number,
               _moment(value), value.value if value.kind == "boolean" else None,
               "%" if value.kind == "percent" else (unit.unit if unit else None),
               unit.scale if unit and unit.scale != 1 else None,
               ("confirmed" if unit or value.kind == "percent" else "unconfirmed") if value.is_number
               else "not_applicable",
               state, False, hidden, "accepted",
               json.dumps({"sheet": source.sheet, "a1": record.get("address")}, ensure_ascii=False), None, None,
               search_key(text))


def _moment(value: Parsed):
    if value.kind == "datetime":
        return value.value
    if value.kind == "date":
        return datetime.combine(value.value, time())
    return None
