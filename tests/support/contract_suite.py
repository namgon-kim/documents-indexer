"""Run one contract test module against every implementation of an interface (plan F-03·F-12)."""
from collections.abc import Callable

import pytest


def implementations(**factories: Callable[[pytest.FixtureRequest], object]):
    """Return a fixture that yields each implementation; e.g. `store = implementations(memory=..., postgres=...)`.

    A factory may call `pytest.skip` (for example when PostgreSQL is not configured).
    """
    @pytest.fixture(params=list(factories), ids=list(factories))
    def _impl(request):
        return factories[request.param](request)
    return _impl
