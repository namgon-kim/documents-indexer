"""A pool of query processes (design §7.1).

Each process runs one job at a time (`sandbox.worker_main`) and is replaced after `max_jobs` jobs, after a crash,
after it spent its memory budget, or when it misses its deadline (the parent kills it). A crash or a kill never
reaches the API or worker process that asked.
"""
import logging
import multiprocessing
import os
import queue
import subprocess
import threading
import time
from multiprocessing.connection import Connection

from indexer.datasets.errors import QUERY_LIMIT, QUERY_TIMEOUT, DatasetQueryError
from indexer.datasets.sandbox import QueryJob, QueryOutput, worker_main
from indexer.observability import log_event

log = logging.getLogger(__name__)

_GRACE_S = 3.0  # the child interrupts itself at the deadline; the parent waits this much longer before a kill
_WATCH_S = 0.2  # how often the parent checks a running query process


def resident_bytes(pid: int | None) -> int | None:
    """The resident memory of a process (Linux `/proc`, otherwise `ps`); None when it cannot be read."""
    if pid is None:
        return None
    try:
        with open(f"/proc/{pid}/statm") as stream:
            return int(stream.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        pass
    try:
        found = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=2,
                               check=False)
        return int(found.stdout.strip()) * 1024 if found.stdout.strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class _Worker:
    def __init__(self, context):
        parent, child = context.Pipe()
        self.conn: Connection = parent
        self.process = context.Process(target=worker_main, args=(child,), daemon=True, name="dataset-query")
        self.process.start()
        child.close()
        self.jobs = 0

    def alive(self) -> bool:
        return self.process.is_alive()

    def stop(self, *, kill: bool = False) -> None:
        try:
            if kill:
                self.process.kill()
            else:
                self.conn.send(None)
        except (OSError, ValueError):
            pass
        self.process.join(timeout=2)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(timeout=2)
        self.conn.close()


class QueryPool:
    def __init__(self, size: int = 2, *, max_jobs: int = 50, wait_s: float = 30.0):
        self._context = multiprocessing.get_context("spawn")
        self._slots: queue.Queue[_Worker | None] = queue.Queue()
        for _ in range(size):
            self._slots.put(None)  # started on first use
        self._max_jobs, self._wait_s = max_jobs, wait_s
        self._closed = False
        self._lock = threading.Lock()
        self._workers: set[_Worker] = set()

    def run(self, job: QueryJob) -> QueryOutput:
        if self._closed:
            raise DatasetQueryError(QUERY_LIMIT, "질의 처리기가 종료되었습니다.")
        try:
            worker = self._slots.get(timeout=self._wait_s)
        except queue.Empty:
            raise DatasetQueryError(QUERY_LIMIT, "질의 처리기가 모두 사용 중입니다. 잠시 후 다시 시도해 주세요.") from None
        keep = False
        try:
            if worker is None or not worker.alive():
                worker = self._start()
            worker.jobs += 1
            reply, keep = self._ask(worker, job)
        finally:
            self._release(worker, keep=keep)
        if reply[0] == "ok":
            return reply[1]
        raise DatasetQueryError(*reply[1])

    def _start(self) -> _Worker:
        worker = _Worker(self._context)
        with self._lock:
            self._workers.add(worker)
        return worker

    def _ask(self, worker: _Worker, job: QueryJob) -> tuple[tuple, bool]:
        try:
            worker.conn.send(job)
            deadline = time.monotonic() + job.limits.timeout_s + _GRACE_S
            while not worker.conn.poll(_WATCH_S):
                # the parent watches the process too: one function call can allocate past the child's own watch
                if (resident_bytes(worker.process.pid) or 0) > job.limits.rss_limit_bytes:
                    log_event(log, "dataset query process went past its memory budget; killing it", logging.WARNING,
                              pid=worker.process.pid)
                    worker.stop(kill=True)
                    return ("error", (QUERY_LIMIT, "질의가 메모리 제한을 넘었습니다. 질의를 줄여 주세요.")), False
                if time.monotonic() >= deadline:
                    log_event(log, "dataset query process missed its deadline; killing it", logging.WARNING,
                              pid=worker.process.pid)
                    worker.stop(kill=True)
                    return ("error", (QUERY_TIMEOUT, "질의 시간이 제한을 넘었습니다.")), False
            status, payload, retire = worker.conn.recv()
        except (EOFError, OSError):
            log_event(log, "dataset query process ended during a query", logging.WARNING, pid=worker.process.pid,
                      exit_code=worker.process.exitcode)
            worker.stop(kill=True)
            return ("error", (QUERY_LIMIT, "질의 처리 중 처리기가 종료되었습니다. 질의를 줄여 주세요.")), False
        return (status, payload), not retire and worker.alive() and worker.jobs < self._max_jobs

    def _release(self, worker: _Worker | None, *, keep: bool) -> None:
        if worker is not None and not keep:
            with self._lock:
                self._workers.discard(worker)
            if worker.alive():
                worker.stop()
            worker = None
        self._slots.put(worker)

    def close(self) -> None:
        self._closed = True
        with self._lock:
            workers, self._workers = list(self._workers), set()
        for worker in workers:
            worker.stop()
