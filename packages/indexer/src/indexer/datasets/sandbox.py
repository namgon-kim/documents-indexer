"""The query process side of dataset queries (design §7.1).

`run_job` loads the Parquet files a request names into an in-memory DuckDB (pyarrow reads them and they are
registered as Arrow tables; SQL never sees a path), creates the trusted views over them, locks the session (no file system, no extensions, configuration
locked, one thread) and runs the SQL, which it validates again against the view names. A timer interrupts the
query at its deadline and a watchdog interrupts it when the process grows past its memory budget; the parent
(`pool.QueryPool`) also kills a process that does not answer in time.
"""
import io
import re
import resource
import sys
import threading
import time
from dataclasses import dataclass, field

import duckdb
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from indexer.datasets.errors import (
    QUERY_LIMIT,
    QUERY_TIMEOUT,
    SQL_INVALID,
    SQL_NOT_ALLOWED,
    DatasetQueryError,
)
from indexer.datasets.masking import mask_message
from indexer.datasets.sql_check import check_sql, require_order


@dataclass(frozen=True)
class SourceFile:
    """A Parquet file loaded as the internal table `name` (never visible to model SQL)."""
    name: str
    path: str


@dataclass(frozen=True)
class QueryLimits:
    timeout_s: float = 15.0
    max_rows: int = 100
    max_bytes: int = 4 * 1024 * 1024
    max_cell_chars: int = 10_000
    memory_limit: str = "1GB"            # DuckDB buffer manager
    rss_limit_bytes: int = 3 * 1024 ** 3  # the whole process, checked by the watchdog


@dataclass(frozen=True)
class QueryJob:
    sources: tuple[SourceFile, ...]
    views: tuple[tuple[str, str], ...]   # (name, trusted SELECT over sources): the only names SQL may read
    sql: str
    limits: QueryLimits = field(default_factory=QueryLimits)
    names: tuple[str, ...] = ()          # column names an error message may keep
    require_order: bool = True


@dataclass(frozen=True)
class QueryOutput:
    arrow_ipc: bytes                     # the kept rows (≤ max_rows) as an Arrow IPC stream
    row_count: int                       # all rows the query produced
    truncated: bool
    elapsed_ms: int


_SETTINGS = {
    "enable_external_access": False,
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
    "allow_community_extensions": False,
    "python_enable_replacements": False,  # SQL never reads Python variables by name
    "threads": 1,
}


def _peak_rss() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


class _Guard:
    """Interrupts the running statement at the deadline or past the memory budget."""

    def __init__(self, con: duckdb.DuckDBPyConnection, limits: QueryLimits):
        self.con, self.limits = con, limits
        self.reason: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def __enter__(self):
        self._deadline = time.monotonic() + self.limits.timeout_s
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()

    def _watch(self) -> None:
        while not self._stop.wait(0.05):
            if time.monotonic() >= self._deadline:
                self.reason = QUERY_TIMEOUT
            elif _peak_rss() > self.limits.rss_limit_bytes:
                self.reason = QUERY_LIMIT
            else:
                continue
            self.con.interrupt()
            return


_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _connect(job: QueryJob) -> duckdb.DuckDBPyConnection:
    for name in [source.name for source in job.sources] + [name for name, _ in job.views]:
        if not _NAME.match(name):
            raise ValueError(f"invalid relation name {name!r}")
    con = duckdb.connect(":memory:", config={**_SETTINGS, "memory_limit": job.limits.memory_limit})
    for source in job.sources:
        # the Arrow table is registered as it is read (no copy); its name is internal, SQL reads views only
        con.register(source.name, pq.read_table(source.path))
    for name, select in job.views:
        con.execute(f'CREATE VIEW "{name}" AS {select}')
    con.execute("SET lock_configuration = true")
    return con


def run_job(job: QueryJob) -> QueryOutput:
    """Validate and run one query. Raises `DatasetQueryError`; messages are masked (design §8.1)."""
    view_names = [name for name, _ in job.views]
    checked = check_sql(job.sql, view_names)
    if job.require_order:
        require_order(checked)
    started = time.monotonic()
    names = (*view_names, *job.names)
    con = _connect(job)
    try:
        with _Guard(con, job.limits) as guard:
            try:
                output = _collect(con, job)
            except duckdb.InterruptException:
                reason = guard.reason or QUERY_TIMEOUT
                raise DatasetQueryError(reason, "질의 시간이 제한을 넘었습니다." if reason == QUERY_TIMEOUT
                                        else "질의가 메모리 제한을 넘었습니다.") from None
            except duckdb.OutOfMemoryException:
                raise DatasetQueryError(QUERY_LIMIT, "질의가 메모리 제한을 넘었습니다.") from None
            except duckdb.PermissionException:
                raise DatasetQueryError(SQL_NOT_ALLOWED, "허용되지 않는 작업입니다.") from None
            except (duckdb.ParserException, duckdb.BinderException, duckdb.CatalogException,
                    duckdb.NotImplementedException) as error:
                raise DatasetQueryError(SQL_INVALID, mask_message(str(error), names=names, runtime=False)) from None
            except duckdb.Error as error:
                raise DatasetQueryError(SQL_INVALID, mask_message(str(error), names=names, runtime=True)) from None
    finally:
        con.close()
    elapsed = int((time.monotonic() - started) * 1000)
    return QueryOutput(arrow_ipc=output[0], row_count=output[1], truncated=output[1] > job.limits.max_rows,
                       elapsed_ms=elapsed)


def _collect(con: duckdb.DuckDBPyConnection, job: QueryJob) -> tuple[bytes, int]:
    limits = job.limits
    reader = con.sql(job.sql).to_arrow_reader(1024)
    kept: list[pa.RecordBatch] = []
    kept_rows = kept_bytes = total = 0
    for batch in reader:
        total += batch.num_rows
        if kept_rows < limits.max_rows:
            part = batch.slice(0, limits.max_rows - kept_rows)
            _check_cells(part, limits.max_cell_chars)
            kept_bytes += part.nbytes
            if kept_bytes > limits.max_bytes:
                raise DatasetQueryError(QUERY_LIMIT, "결과가 너무 큽니다. 열이나 행을 줄여 주세요.")
            kept.append(part)
            kept_rows += part.num_rows
    sink = io.BytesIO()
    with pa.ipc.new_stream(sink, reader.schema) as writer:
        for batch in kept:
            writer.write_batch(batch)
    return sink.getvalue(), total


def _check_cells(batch: pa.RecordBatch, max_chars: int) -> None:
    for column in batch.columns:
        if pa.types.is_string(column.type) or pa.types.is_large_string(column.type):
            longest = pc.max(pc.utf8_length(column)).as_py()
            if longest is not None and longest > max_chars:
                raise DatasetQueryError(QUERY_LIMIT, f"결과 셀이 {max_chars}자를 넘습니다. 집계 범위를 줄여 주세요.")


def worker_main(conn) -> None:
    """Entry of a pooled query process. Each reply is `(status, payload, retire)`: `("ok", QueryOutput, …)` or
    `("error", (code, message), …)`; `retire` tells the pool the process ends after this reply (its memory budget
    is spent)."""
    while True:
        try:
            job = conn.recv()
        except EOFError:
            return
        if job is None:
            return
        try:
            reply: tuple = ("ok", run_job(job))
        except DatasetQueryError as error:
            reply = ("error", (error.code, error.message))
        except MemoryError:
            reply = ("error", (QUERY_LIMIT, "질의가 메모리 제한을 넘었습니다."))
        except Exception as error:  # noqa: BLE001 - reported without its message, which may carry values
            reply = ("error", (QUERY_LIMIT, f"질의 처리 중 오류가 발생했습니다({type(error).__name__})."))
        retire = _peak_rss() > job.limits.rss_limit_bytes
        conn.send((*reply, retire))
        if retire:
            return
