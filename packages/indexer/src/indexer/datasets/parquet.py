"""Parquet files of the dataset layers (design §6.4).

`LayerWriter` streams rows into one Parquet file (ZSTD, row groups of 128k rows) with the Arrow types of the
column definitions, and accumulates the logical content hash of the rows in order: the same table gives the
same hash whatever library writes the bytes.
"""
import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

ROW_GROUP = 128 * 1024
_BATCH = 8192
_DECIMAL = re.compile(r"^DECIMAL\((\d+),(\d+)\)$")
_SIMPLE = {
    "VARCHAR": pa.string(), "DATE": pa.date32(), "TIMESTAMP": pa.timestamp("us"), "TIME": pa.time64("us"),
    "BOOLEAN": pa.bool_(), "BIGINT": pa.int64(), "INTEGER": pa.int32(), "INTEGER[]": pa.list_(pa.int32()),
}


def arrow_type(sql_type: str) -> pa.DataType:
    match = _DECIMAL.match(sql_type)
    if match:
        return pa.decimal128(int(match[1]), int(match[2]))
    return _SIMPLE[sql_type]


def arrow_schema(columns: Sequence[tuple[str, str]]) -> pa.Schema:
    return pa.schema([pa.field(name, arrow_type(sql_type)) for name, sql_type in columns])


@dataclass(frozen=True)
class LayerFile:
    path: Path
    rows: int
    bytes: int
    sha256: str
    content_hash: str


class LayerWriter:
    def __init__(self, path: Path, columns: Sequence[tuple[str, str]]):
        self.path, self.columns = path, list(columns)
        self.schema = arrow_schema(self.columns)
        self._writer = pq.ParquetWriter(path, self.schema, compression="zstd")
        self._buffer: list[tuple] = []
        self._rows = 0
        self._hash = hashlib.sha256(repr(self.columns).encode())

    def write(self, rows: Iterable[Sequence]) -> None:
        for row in rows:
            if len(row) != len(self.columns):
                raise ValueError("a row does not match the layer's columns")
            self._hash.update(repr(tuple(row)).encode())
            self._buffer.append(tuple(row))
            if len(self._buffer) >= _BATCH:
                self._flush()

    def _flush(self) -> None:
        if not self._buffer:
            return
        arrays = [pa.array([row[index] for row in self._buffer], type=field.type)
                  for index, field in enumerate(self.schema)]
        self._writer.write_batch(pa.record_batch(arrays, schema=self.schema), row_group_size=ROW_GROUP)
        self._rows += len(self._buffer)
        self._buffer = []

    def close(self) -> LayerFile:
        self._flush()
        self._writer.close()
        digest = hashlib.sha256()
        with self.path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return LayerFile(self.path, self._rows, self.path.stat().st_size, digest.hexdigest(),
                         "sha256:" + self._hash.hexdigest())

    def abort(self) -> None:
        try:
            self._writer.close()
        finally:
            self.path.unlink(missing_ok=True)


def footer_rows(path: Path) -> int:
    """Rows the file's footer declares (the write is checked against it before the catalog records it)."""
    return pq.ParquetFile(path).metadata.num_rows
