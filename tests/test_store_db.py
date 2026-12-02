"""Plan F-02 PostgreSQL base: schema tokens, migration files and the forward-only migration runner."""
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


def test_f02_migration_files_are_ordered_and_name_their_reversibility():
    migrations = load_migrations()
    assert [migration.version for migration in migrations] == sorted(migration.version for migration in migrations)
    assert all("Reversible:" in migration.sql.splitlines()[0] for migration in migrations)


def test_f02_bad_migration_names_are_rejected(tmp_path):
    (tmp_path / "1_bad.sql").write_text("SELECT 1", encoding="utf-8")
    with pytest.raises(ValueError):
        load_migrations(tmp_path)


def test_f02_a_directory_without_migrations_is_refused(tmp_path):
    with pytest.raises(ValueError, match="no migration files"):
        load_migrations(tmp_path)


def test_f02_database_url_comes_from_the_environment_setting(monkeypatch):
    from indexer.config import Config

    monkeypatch.setenv(database.DATABASE_URL_ENV, "postgresql://example/db")
    assert Config.from_env().database_url == "postgresql://example/db"
    with pytest.raises(ValueError):
        Database.from_url("")


@pytest.mark.postgres
def test_f02_migrate_is_idempotent_and_rejects_edited_migrations(request):
    db = postgres_database(request)  # already migrated once
    assert migrate(db) == []
    with db.transaction() as conn:
        versions = [row["version"] for row in db.all(conn, "SELECT version FROM {meta}.schema_migrations")]
        assert versions == [migration.version for migration in load_migrations()]
    edited = [*load_migrations()[:-1], Migration(load_migrations()[-1].version, "edited", "SELECT 1")]
    with pytest.raises(RuntimeError):
        migrate(db, edited)
