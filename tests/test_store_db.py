"""Plan F-02 PostgreSQL base: schema tokens, the database setting and the schema file runner."""
import pytest
from indexer.store import db as database
from indexer.store.db import Database, Migration, load_migrations, migrate

from tests.support.stores import postgres_database


def test_f02_schema_tokens_get_the_prefix():
    db = Database(lambda: None, schema_prefix="t1_")
    assert db.sql("SELECT * FROM {runs}.runs JOIN {security}.states") == \
        'SELECT * FROM "t1_runs".runs JOIN "t1_security".states'
    assert db.sql("SELECT '{unknown}'") == "SELECT '{unknown}'"
    with pytest.raises(ValueError):
        Database(lambda: None, schema_prefix='x"; DROP')


def test_f02_database_url_comes_from_the_environment_setting(monkeypatch):
    from indexer.config import Config

    monkeypatch.setenv(database.DATABASE_URL_ENV, "postgresql://example/db")
    assert Config.from_env().database_url == "postgresql://example/db"
    with pytest.raises(ValueError):
        Database.from_url("")


@pytest.mark.postgres
def test_f02_migrate_twice_does_nothing_and_an_edited_applied_file_is_refused(request):
    db = postgres_database(request)  # already applied once
    assert migrate(db) == []
    *applied, last = load_migrations()
    with pytest.raises(RuntimeError, match="was edited"):
        migrate(db, [*applied, Migration(last.version, last.name, last.sql + "-- edited")])
