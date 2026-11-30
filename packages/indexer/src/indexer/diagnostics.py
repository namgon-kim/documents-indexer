"""Opt-in request-local ranking trace (stage → chunk ids, ranks, scores); never records query or document text."""
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

_current = ContextVar('rag_diagnostic_trace', default=None)


@contextmanager
def capture_trace():
    trace = {'trace_id': str(uuid4()), 'stages': {}}
    token = _current.set(trace)
    try:
        yield trace
    finally:
        _current.reset(token)


def active():
    return _current.get() is not None


def record(stage, value):
    trace = _current.get()
    if trace is not None:
        trace['stages'][stage] = value


def ranking(stage, hits):
    if active():
        record(stage, [{'chunk_id': hit.chunk_id, 'rank': index, 'score': hit.score}
                       for index, hit in enumerate(hits, 1)])
