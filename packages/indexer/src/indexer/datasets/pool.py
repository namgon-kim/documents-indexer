"""A pool of query processes (design §7.1).

Each process runs one job at a time (`sandbox.worker_main`) and is replaced after `max_jobs` jobs, after a crash,
after it spent its memory budget, or when it misses its deadline (the parent kills it). A crash or a kill never
reaches the API or worker process that asked.
"""
import logging
import multiprocessing
import queue
import threading
from multiprocessing.connection import Connection

from indexer.datasets.errors import QUERY_LIMIT, QUERY_TIMEOUT, DatasetQueryError
from indexer.datasets.sandbox import QueryJob, QueryOutput, worker_main

log = logging.getLogger(__name__)

_GRACE_S = 3.0  # the child interrupts itself at the deadline; the parent waits this much longer before a kill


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
            if not worker.conn.poll(job.limits.timeout_s + _GRACE_S):
                log.warning("dataset query process missed its deadline; killing pid %s", worker.process.pid)
                worker.stop(kill=True)
                return ("error", (QUERY_TIMEOUT, "질의 시간이 제한을 넘었습니다.")), False
            status, payload, retire = worker.conn.recv()
        except (EOFError, OSError):
            log.warning("dataset query process %s ended during a query (exit code %s)",
                        worker.process.pid, worker.process.exitcode)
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
