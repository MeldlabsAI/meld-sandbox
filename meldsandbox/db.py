"""Thread-local SQLite/PostgreSQL metadata store with versioned migrations.

SQLite keeps local development dependency-free. Production deployments select
PostgreSQL with MELD_SANDBOX_DATABASE_URL.

Schema changes are append-only entries in MIGRATIONS. Each runs once, inside its own
transaction, and is recorded in schema_migrations. Concurrent API replicas serialize on
a PostgreSQL advisory lock (SQLite: an immediate write transaction).
"""
import json
import sqlite3
import threading
import time
from contextlib import contextmanager

from .config import DATABASE_URL, DB_PATH

MIGRATION_LOCK = 742061915204238415
RECONCILER_LOCK = 742061915204238414


def _statements(sql):
    return [s for s in (x.strip() for x in sql.split(";")) if s]


def _columns(c, dialect, table):
    if dialect == "postgres":
        rows = c.execute("SELECT column_name FROM information_schema.columns WHERE table_name=?", (table,)).fetchall()
        return {r["column_name"] for r in rows}
    return {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}


def _add_columns(c, dialect, table, columns):
    existing = _columns(c, dialect, table)
    for name, ddl in columns:
        if name not in existing:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def _m1_baseline(c, dialect):
    """Baseline schema for Meld Sandbox Community Edition."""
    for statement in _statements("""
CREATE TABLE IF NOT EXISTS runners (
 id TEXT PRIMARY KEY, url TEXT NOT NULL, last_seen DOUBLE PRECISION NOT NULL, info TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS environments (
 id TEXT PRIMARY KEY, org_id TEXT NOT NULL, name TEXT, runner_id TEXT,
 desired_state TEXT NOT NULL, observed_state TEXT NOT NULL,
 cpu INTEGER NOT NULL, memory DOUBLE PRECISION NOT NULL, disk DOUBLE PRECISION NOT NULL,
 layers TEXT NOT NULL, env TEXT NOT NULL, network_block_all INTEGER NOT NULL,
 network_allow_cidrs TEXT NOT NULL DEFAULT '[]', network_allow_ports TEXT NOT NULL DEFAULT '[]',
 network_allow_domains TEXT NOT NULL DEFAULT '[]',
 idle_timeout INTEGER, auto_archive INTEGER NOT NULL DEFAULT 0, fork_from TEXT,
 image_id TEXT, image_ref TEXT,
 volumes TEXT NOT NULL DEFAULT '[]', secrets TEXT NOT NULL DEFAULT '[]',
 pooled INTEGER NOT NULL DEFAULT 0, archive_bytes BIGINT,
 labels TEXT NOT NULL DEFAULT '{}',
 created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
 last_activity DOUBLE PRECISION NOT NULL, error TEXT, deleted_at DOUBLE PRECISION,
 FOREIGN KEY(runner_id) REFERENCES runners(id)
);
CREATE INDEX IF NOT EXISTS environments_org ON environments(org_id, deleted_at);
CREATE INDEX IF NOT EXISTS environments_page ON environments(org_id, created_at, id);
CREATE INDEX IF NOT EXISTS environments_runner ON environments(runner_id, deleted_at);
CREATE TABLE IF NOT EXISTS environment_labels (
 environment_id TEXT NOT NULL, org_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
 PRIMARY KEY(environment_id, key)
);
CREATE INDEX IF NOT EXISTS environment_labels_lookup ON environment_labels(org_id, key, value);
CREATE TABLE IF NOT EXISTS snapshots (
 id TEXT PRIMARY KEY, org_id TEXT NOT NULL, environment_id TEXT NOT NULL,
 name TEXT NOT NULL, runner_id TEXT NOT NULL, size BIGINT,
 layers TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL, deleted_at DOUBLE PRECISION,
 UNIQUE(org_id, name), FOREIGN KEY(environment_id) REFERENCES environments(id)
);
CREATE TABLE IF NOT EXISTS tasks (
 id TEXT PRIMARY KEY, org_id TEXT NOT NULL, environment_id TEXT NOT NULL,
 kind TEXT NOT NULL, status TEXT NOT NULL, request TEXT NOT NULL,
 result TEXT, created_at DOUBLE PRECISION NOT NULL, started_at DOUBLE PRECISION,
 finished_at DOUBLE PRECISION, FOREIGN KEY(environment_id) REFERENCES environments(id)
);
CREATE INDEX IF NOT EXISTS tasks_env ON tasks(environment_id, created_at);
CREATE TABLE IF NOT EXISTS idempotency (
 org_id TEXT NOT NULL, key TEXT NOT NULL, method TEXT NOT NULL, path TEXT NOT NULL,
 request_hash TEXT NOT NULL, status INTEGER NOT NULL, response TEXT NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, PRIMARY KEY(org_id, key)
);
CREATE TABLE IF NOT EXISTS images (
 id TEXT PRIMARY KEY, org_id TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
 state TEXT NOT NULL, source TEXT NOT NULL, steps TEXT NOT NULL, metadata TEXT NOT NULL,
 config TEXT, size BIGINT, digest TEXT, error TEXT, runner_id TEXT,
 created_at DOUBLE PRECISION NOT NULL, ready_at DOUBLE PRECISION, deleted_at DOUBLE PRECISION,
 UNIQUE(org_id, name, version)
);
CREATE TABLE IF NOT EXISTS volumes (
 id TEXT PRIMARY KEY, org_id TEXT NOT NULL, name TEXT NOT NULL, size DOUBLE PRECISION NOT NULL,
 runner_id TEXT NOT NULL, portable INTEGER NOT NULL, created_at DOUBLE PRECISION NOT NULL,
 deleted_at DOUBLE PRECISION
);
CREATE UNIQUE INDEX IF NOT EXISTS volumes_name ON volumes(org_id, name) WHERE deleted_at IS NULL;
CREATE TABLE IF NOT EXISTS secrets (
 org_id TEXT NOT NULL, name TEXT NOT NULL, ciphertext TEXT NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(org_id, name)
);
CREATE TABLE IF NOT EXISTS previews (
 id TEXT PRIMARY KEY, org_id TEXT NOT NULL, environment_id TEXT NOT NULL, port INTEGER NOT NULL,
 public INTEGER NOT NULL, created_at DOUBLE PRECISION NOT NULL,
 expires_at DOUBLE PRECISION NOT NULL, revoked_at DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS previews_env ON previews(environment_id, port);
CREATE TABLE IF NOT EXISTS pools (
 org_id TEXT NOT NULL, name TEXT NOT NULL, count INTEGER NOT NULL, spec TEXT NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(org_id, name)
)"""):
        c.execute(statement)


MIGRATIONS = [
    (1, "baseline", _m1_baseline),
]
SCHEMA_VERSION = MIGRATIONS[-1][0]


class _PostgresConnection:
    """Translate the small qmark SQL subset used by the control plane."""

    def __init__(self, connection):
        self.raw = connection

    @staticmethod
    def sql(statement):
        return statement.replace("?", "%s")

    def execute(self, statement, args=()):
        return self.raw.execute(self.sql(statement), args)


class Database:
    def __init__(self):
        self.postgres = bool(DATABASE_URL)
        self.dialect = "postgres" if self.postgres else "sqlite"
        self.local = threading.local()
        self._leader = not self.postgres
        if self.postgres:
            # Import lazily so the local SQLite development mode remains usable
            # even when only the minimal source dependencies are installed.
            import psycopg
            from psycopg.rows import dict_row

            self._psycopg = psycopg
            self._dict_row = dict_row
            deadline = time.monotonic() + 30
            while True:
                try:
                    self.migrate()
                    break
                except psycopg.OperationalError:
                    self.local.conn = None
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(1)
        else:
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            self._conn().execute("PRAGMA journal_mode=WAL")
            self.migrate()

    def migrate(self):
        """Apply pending migrations once, even when several replicas start together."""
        c = self._conn()
        if self.postgres:
            c.execute("SELECT pg_advisory_lock(?)", (MIGRATION_LOCK,))
        try:
            c.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                         version INTEGER PRIMARY KEY, name TEXT NOT NULL,
                         applied_at DOUBLE PRECISION NOT NULL)""")
            for version, name, migration in MIGRATIONS:
                with self.tx(immediate=True) as tx:
                    if tx.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone():
                        continue
                    migration(tx, self.dialect)
                    tx.execute("INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                               (version, name, time.time()))
        finally:
            if self.postgres:
                c.execute("SELECT pg_advisory_unlock(?)", (MIGRATION_LOCK,))

    def schema_version(self):
        row = self.one("SELECT max(version) AS v FROM schema_migrations")
        return row["v"] if row else 0

    def _conn(self):
        connection = getattr(self.local, "conn", None)
        if connection is not None and (not self.postgres or not connection.raw.closed):
            return connection
        if self.postgres:
            raw = self._psycopg.connect(DATABASE_URL, autocommit=True, row_factory=self._dict_row)
            connection = _PostgresConnection(raw)
        else:
            connection = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None,
                                         check_same_thread=False)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=30000")
        self.local.conn = connection
        return connection

    @contextmanager
    def connection(self):
        yield self._conn()

    @contextmanager
    def tx(self, immediate=False):
        connection = self._conn()
        if self.postgres:
            with connection.raw.transaction():
                yield connection
            return
        connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise

    def one(self, sql, args=()):
        return self._conn().execute(sql, args).fetchone()

    def all(self, sql, args=()):
        return self._conn().execute(sql, args).fetchall()

    def execute(self, sql, args=()):
        return self._conn().execute(sql, args)

    def acquire_reconciler_leadership(self):
        """Elect one reconciler per PostgreSQL cluster using a session lock."""
        if self._leader:
            return True
        row = self.one("SELECT pg_try_advisory_lock(?) AS acquired", (RECONCILER_LOCK,))
        self._leader = bool(row["acquired"])
        return self._leader


def env_dict(row):
    if row is None:
        return None
    data = dict(row)
    data["layers"] = json.loads(data["layers"])
    data["env"] = json.loads(data["env"])
    data["network_block_all"] = bool(data["network_block_all"])
    for key in ("network_allow_cidrs", "network_allow_ports", "network_allow_domains", "volumes", "secrets"):
        data[key] = json.loads(data.get(key) or "[]")
    data["labels"] = json.loads(data.get("labels") or "{}")
    data["auto_archive"] = bool(data["auto_archive"])
    data["pooled"] = bool(data.get("pooled"))
    return data
