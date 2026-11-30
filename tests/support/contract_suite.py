"""Run one contract test module against every implementation of an interface (plan F-03·F-12)."""
from collections.abc import Callable

import pytest


def implementations(**factories: Callable[[pytest.FixtureRequest], object]):
    """Return a fixture that yields each implementation; e.g. `store = implementations(memory=..., postgres=...)`.

    A factory may call `pytest.skip` (for example when PostgreSQL is not configured). The `postgres`
    implementation carries the `postgres` marker so `pytest -m postgres` selects it.
    """
    params = [pytest.param(name, marks=pytest.mark.postgres) if name == "postgres" else name for name in factories]

    @pytest.fixture(params=params, ids=list(factories))
    def _impl(request):
        return factories[request.param](request)
    return _impl
