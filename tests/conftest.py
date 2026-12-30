"""Shared fixtures. PostgreSQL tests run only when INDEXER_TEST_DATABASE_URL is set (plan F-12)."""
import os
import uuid

import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "postgres: needs INDEXER_TEST_DATABASE_URL and psycopg")
    config.addinivalue_line("markers", "layout_model: reads a PDF with the real layout model")


@pytest.fixture(autouse=True)
def fixed_layout_blocks(request, monkeypatch):
    """A PDF's blocks are an input of the code under test: every page is one body text block, whatever it holds. Only
    a test marked `layout_model` runs the model (seconds a page, tens of seconds where it finds a table)."""
    if request.node.get_closest_marker("layout_model"):
        return
    from indexer.ingestion.routes import pdf_pages
    from indexer.ingestion.routes.pdf_blocks import Block
    from pypdf import PdfReader

    monkeypatch.setattr(pdf_pages, "layout_blocks", lambda path: {
        number: [Block("text", (0, 0, 100_000, 100_000))] for number in range(1, len(PdfReader(path).pages) + 1)})


@pytest.fixture(scope="session")
def pg_dsn():
    """A database of this test process's own, dropped at the end of the session. Parallel workers therefore
    share neither rows nor advisory locks (PostgreSQL scopes those to a database). The role of
    INDEXER_TEST_DATABASE_URL needs CREATEDB."""
    server = os.environ.get("INDEXER_TEST_DATABASE_URL")
    if not server:
        pytest.skip("INDEXER_TEST_DATABASE_URL is not set")
    psycopg = pytest.importorskip("psycopg")
    from psycopg.conninfo import make_conninfo

    name = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield make_conninfo(server, dbname=name)
    finally:
        with psycopg.connect(server, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def pg_store_schemas(pg_dsn):
    """The store schemas, migrated once per test process: (schema prefix, the TRUNCATE that empties them)."""
    from indexer.store.db import Database, migrate

    prefix = "store_"
    db = Database.from_url(pg_dsn, schema_prefix=prefix, max_size=1)
    try:
        migrate(db)
        with db.transaction() as conn:
            tables = [row["name"] for row in db.all(conn, """SELECT format('%%I.%%I', schemaname, tablename) AS name
                FROM pg_tables WHERE schemaname = ANY(%s) AND NOT (schemaname = %s AND tablename = %s)""",
                                                     (list(db.schemas.values()), db.schemas["meta"],
                                                      "schema_migrations"))]
            # Emptying the tables must give back the freshly migrated state.
            seeded = [table for table in tables
                      if db.one(conn, f"SELECT EXISTS (SELECT 1 FROM {table}) AS found")["found"]]
            assert not seeded, f"the migrations insert rows, which TRUNCATE between tests would lose: {seeded}"
    finally:
        db.close()
    return prefix, f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"


@pytest.fixture
def pg_schema_prefix(pg_dsn, pg_store_schemas):
    """The prefix of the store schemas, emptied before the test."""
    import psycopg

    prefix, truncate = pg_store_schemas
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute("SET lock_timeout = '10s'")  # a transaction an earlier test left open fails this, not hangs
        conn.execute(truncate)
    return prefix
