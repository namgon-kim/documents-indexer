"""PostgreSQL connection, transaction and migration runner (plan F-02).

- The database is reached by one operator setting, `INDEXER_DATABASE_URL` (`Config.database_url`).
- Each store module owns one PostgreSQL schema (`documents`, `security`, `runs`, `registry`, ...). SQL text
  names them with `{documents}`-style tokens so tests can give every run its own prefixed schemas.
- `Database.transaction()` passes one connection through every store call made inside it, so a business
  operation that spans stores (document registration + initial security state) commits or rolls back as one.
  `before_commit` defers a statement to the end of the transaction (document progress events).
- Migrations are ordered `NNNN_name.sql` files in `store/migrations`, applied forward only and recorded in
  `{meta}.schema_migrations` with a checksum. Re-running applies nothing; an edited applied file is an error.
  Until the first release there is only the baseline, edited in place (AGENTS.md): an already deployed database is
  changed, recorded checksum included, by a one-off script provided outside the repository.
"""
import contextvars
import hashlib
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from indexer.deadline import remaining
from indexer.store.errors import store_error

DATABASE_URL_ENV = "INDEXER_DATABASE_URL"
SCHEMAS = ("meta", "documents", "security", "runs", "registry", "model", "jobs", "publication", "search",
           "dataset")
MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_TOKEN = re.compile(r"\{(" + "|".join(SCHEMAS) + r")\}")
_PREFIX = re.compile(r"[a-z][a-z0-9_]{0,40}")
_MIGRATION_FILE = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")
_MIGRATION_LOCK = 4_502_001  # pg_advisory_xact_lock key serializing concurrent migration runs


def jsonb(value: Any) -> Jsonb | None:
    return None if value is None else Jsonb(value)


class Database:
    """Connection source plus schema names. Use `transaction()` for every statement."""

    def __init__(self, connect, *, schema_prefix: str = "", close=None, lock_connect=None):
        if schema_prefix and not _PREFIX.fullmatch(schema_prefix):
            raise ValueError("schema prefix must be lower-case letters, digits and underscores")
        self._connect = connect
        # Advisory locks wait on connections of their own (not the pool's): a lock holder still gets a pool
        # connection for its checks however many waiters there are (`advisory_lock`).
        self._lock_connect = lock_connect or connect
        self._close = close
        self.schema_prefix = schema_prefix
        self.schemas = {name: f"{schema_prefix}{name}" for name in SCHEMAS}
        self._current: contextvars.ContextVar[psycopg.Connection | None] = contextvars.ContextVar(
            f"indexer_db_{id(self)}", default=None)
        self._pending: contextvars.ContextVar[list[Callable[[psycopg.Connection], None]] | None] = \
            contextvars.ContextVar(f"indexer_db_pending_{id(self)}", default=None)

    @classmethod
    def from_url(cls, url: str, *, schema_prefix: str = "", min_size: int = 1, max_size: int = 10) -> "Database":
        from psycopg_pool import ConnectionPool

        if not url:
            raise ValueError(f"{DATABASE_URL_ENV} is not set")
        pool = ConnectionPool(url, min_size=min_size, max_size=max_size, kwargs={"autocommit": True}, open=True)
        return cls(pool.connection, schema_prefix=schema_prefix, close=pool.close,
                   lock_connect=lambda: psycopg.connect(url, autocommit=True))

    def close(self) -> None:
        if self._close:
            self._close()

    def sql(self, text: str) -> str:
        return _TOKEN.sub(lambda match: f'"{self.schemas[match.group(1)]}"', text)

    @contextmanager
    def transaction(self) -> Iterator[psycopg.Connection]:
        """Join the transaction already open in this context, or open one (commit on success).

        Opened inside a tool call (`indexer.deadline`), the transaction's statements are bounded by the call's
        remaining time (`SET LOCAL statement_timeout`, ended with the transaction) and a statement cancelled by
        it is the store error `DEADLINE_EXCEEDED`. Outside a tool call nothing changes."""
        current = self._current.get()
        if current is not None:
            yield current
            return
        left = remaining()
        if left is not None and left <= 0:
            raise store_error("DEADLINE_EXCEEDED", "the tool call passed its deadline")
        try:
            with self._connect() as conn, conn.transaction():
                conn.execute("SET LOCAL TIME ZONE 'UTC'")
                if left is not None:
                    conn.execute(f"SET LOCAL statement_timeout = {max(1, int(left * 1000))}")
                token, pending = self._current.set(conn), self._pending.set([])
                try:
                    yield conn
                    for action in self._pending.get():  # last statements before the commit (`before_commit`)
                        action(conn)
                finally:
                    self._pending.reset(pending)
                    self._current.reset(token)
        except psycopg.errors.QueryCanceled as error:
            if left is None:
                raise
            raise store_error("DEADLINE_EXCEEDED", "the tool call passed its deadline") from error

    @contextmanager
    def advisory_lock(self, name: str) -> Iterator[None]:
        """Hold a transaction-scoped advisory lock named `name` on a connection of its own — outside the pool and
        independent of any transaction open in this context (it locks nothing else, so it cannot close a row-lock
        cycle, and waiters never take the pool's connections)."""
        with self._lock_connect() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (name,))
            yield

    def before_commit(self, action: Callable[[psycopg.Connection], None]) -> None:
        """Run `action` at the end of the current transaction, after every other statement of it (in the order
        registered; not at all when the transaction fails). A lock that only such actions take is the last lock
        of every transaction: whoever holds it never waits for a row lock, so it cannot close a lock cycle."""
        pending = self._pending.get()
        if pending is None:
            raise RuntimeError("before_commit needs an open transaction")
        pending.append(action)

    def one(self, conn: psycopg.Connection, text: str, params: Sequence | Mapping | None = None) -> dict | None:
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(self.sql(text), params)
            return cursor.fetchone()

    def all(self, conn: psycopg.Connection, text: str, params: Sequence | Mapping | None = None) -> list[dict]:
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(self.sql(text), params)
            return cursor.fetchall()

    def run(self, conn: psycopg.Connection, text: str, params: Sequence | Mapping | None = None) -> int:
        with conn.cursor() as cursor:
            cursor.execute(self.sql(text), params)
            return cursor.rowcount


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()


def load_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    found = []
    for path in sorted(directory.glob("*.sql")):
        match = _MIGRATION_FILE.fullmatch(path.name)
        if not match:
            raise ValueError(f"migration file name must look like 0001_name.sql: {path.name}")
        found.append(Migration(match.group(1), path.stem, path.read_text(encoding="utf-8")))
    versions = [migration.version for migration in found]
    if len(set(versions)) != len(versions):
        raise ValueError("duplicate migration version")
    if not found:
        # An installed package without its migration files would otherwise start against an empty schema.
        raise ValueError(f"no migration files in {directory}")
    return found


def migrate(db: Database, migrations: list[Migration] | None = None) -> list[str]:
    """Apply pending migrations in order inside one transaction. Returns the applied versions."""
    migrations = load_migrations() if migrations is None else migrations
    with db.transaction() as conn:
        db.run(conn, "SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
        db.run(conn, "CREATE SCHEMA IF NOT EXISTS {meta}")
        db.run(conn, """CREATE TABLE IF NOT EXISTS {meta}.schema_migrations (
            version text PRIMARY KEY, name text NOT NULL, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now())""")
        applied = {row["version"]: row for row in db.all(conn, "SELECT * FROM {meta}.schema_migrations")}
        done = []
        for migration in migrations:
            if migration.version in applied:
                if applied[migration.version]["checksum"] != migration.checksum:
                    raise RuntimeError(f"applied migration {migration.name} was edited: the database does not match this build")
                continue
            db.run(conn, migration.sql)
            db.run(conn, "INSERT INTO {meta}.schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                   (migration.version, migration.name, migration.checksum))
            done.append(migration.version)
        return done
