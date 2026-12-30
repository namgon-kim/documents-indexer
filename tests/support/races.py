"""Overlapping two store calls on purpose.

A race test holds one call's transaction open and lets another run into it. How long "open" lasts must not be a
delay: on a loaded machine the other thread may reach the database after the commit, and the two calls then run
one after the other while the test still passes. The holder therefore waits until the other call is seen waiting
for a lock, or has ended.
"""
import threading
import time
from contextlib import contextmanager

from indexer.store.errors import StoreError


class _WatchedLock:
    """The memory database's lock, noting that a thread had to wait for it."""

    def __init__(self, lock):
        self._lock = lock
        self.contended = threading.Event()

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            self.contended.set()
            self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


@contextmanager
def lock_watch(db):
    """Yield `waited_for(thread)`: block until a transaction of `db` waits for a lock (True) or `thread` ended
    without waiting (False). Set up before the other thread starts. On PostgreSQL every lock wait of the database
    counts: a test process has a database of its own (`pg_dsn`), and only the test's threads use it."""
    if hasattr(db, "_lock_connect"):  # PostgreSQL
        with db._lock_connect() as probe:  # outside the pool and any open transaction, autocommit
            def waiting():
                return probe.execute("""SELECT count(*) FROM pg_stat_activity
                    WHERE datname = current_database() AND wait_event_type = 'Lock'""").fetchone()[0] > 0

            yield lambda thread: _wait(waiting, thread)
        return
    original = db._lock
    db._lock = watched = _WatchedLock(original)
    try:
        yield lambda thread: _wait(watched.contended.is_set, thread)
    finally:
        db._lock = original


def _wait(waiting, thread: threading.Thread, timeout: float = 30) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if waiting():
            return True
        if thread.ident is not None and not thread.is_alive():  # started and ended
            return False
        assert time.monotonic() < deadline, "the other call neither waited for a lock nor ended"
        time.sleep(0.005)


def race(db, first, second):
    """Outcomes of `first` (held open before commit) and of `second`, started once `first` wrote. `second` must
    have had to wait for `first`: otherwise the two did not overlap and the test would check nothing."""
    written, outcomes, waited = threading.Event(), {}, []

    def attempt(name, call, hold):
        try:
            if hold:
                with db.transaction():
                    value = call()
                    written.set()
                    waited.append(waited_for(threads[1]))
            else:
                assert written.wait(30)
                value = call()
            outcomes[name] = ("ok", value)
        except StoreError as error:
            outcomes[name] = ("error", error.code)
        except Exception as error:  # noqa: BLE001 - a raw driver error (unique violation) is a failed race
            outcomes[name] = ("crash", type(error).__name__)
        finally:
            if hold:
                written.set()  # a first call that failed must not leave the second waiting

    threads = [threading.Thread(target=attempt, args=("first", first, True)),
               threading.Thread(target=attempt, args=("second", second, False))]
    with lock_watch(db) as waited_for:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert waited == [True], ("the second call did not wait for the first", waited, outcomes)
    return outcomes["first"], outcomes["second"]
