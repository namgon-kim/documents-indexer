"""Shared fixtures. PostgreSQL tests run only when INDEXER_TEST_DATABASE_URL is set (plan F-12)."""
import os
import uuid

import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "postgres: needs INDEXER_TEST_DATABASE_URL and psycopg")


@pytest.fixture(scope="session")
def pg_dsn():
    dsn = os.environ.get("INDEXER_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("INDEXER_TEST_DATABASE_URL is not set")
    return dsn


@pytest.fixture
def pg_conn(pg_dsn):
    """A connection whose search_path is an isolated, dropped-after-test schema."""
    psycopg = pytest.importorskip("psycopg")
    schema = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(pg_dsn, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
    try:
        with psycopg.connect(pg_dsn, options=f"-c search_path={schema}") as conn:
            yield conn
    finally:
        with psycopg.connect(pg_dsn, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
