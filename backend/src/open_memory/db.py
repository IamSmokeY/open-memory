"""The database under everything: SQLite locally, Postgres (Neon) deployed.

Every user's memory shares one set of tables with an `owner` on every row.
The SQL is shared, written with `?` placeholders (rewritten for Postgres);
only search differs, behind `db.kind`. Everything is async, and connections
open on first use inside the event loop using them.
"""

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

log = logging.getLogger("open_memory")


def _graph_tables(text_index: str) -> str:
    # Composite keys isolate owners, including repeated root/me IDs.
    return f"""
CREATE TABLE IF NOT EXISTS nodes (
    owner       TEXT NOT NULL,
    id          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    type        TEXT NOT NULL,
    label       TEXT NOT NULL,
    aliases     TEXT NOT NULL DEFAULT '[]',
    summary     TEXT,
    content     TEXT,
    properties  TEXT NOT NULL DEFAULT '{{}}',
    status      TEXT NOT NULL DEFAULT 'active',
    valid_from  TEXT,
    valid_to    TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    revision    INTEGER NOT NULL DEFAULT 1{text_index},
    PRIMARY KEY (owner, id)
);
CREATE INDEX IF NOT EXISTS nodes_kind_type ON nodes (owner, kind, type, status, id);
CREATE INDEX IF NOT EXISTS nodes_type ON nodes (owner, type, status, id);
-- The feed: one person's current memories, newest first, a page at a time.
CREATE INDEX IF NOT EXISTS nodes_recent ON nodes (owner, kind, status, created_at, id);

-- Normalized label and aliases, for "find the node called X".
CREATE TABLE IF NOT EXISTS node_names (
    owner    TEXT NOT NULL,
    name     TEXT NOT NULL,
    node_id  TEXT NOT NULL,
    PRIMARY KEY (owner, name, node_id),
    FOREIGN KEY (owner, node_id) REFERENCES nodes (owner, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS node_names_node ON node_names (owner, node_id);

CREATE TABLE IF NOT EXISTS edges (
    owner       TEXT NOT NULL,
    id          TEXT NOT NULL,
    from_id     TEXT NOT NULL,
    to_id       TEXT NOT NULL,
    type        TEXT NOT NULL,
    properties  TEXT NOT NULL DEFAULT '{{}}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    revision    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (owner, id),
    UNIQUE (owner, from_id, type, to_id),
    FOREIGN KEY (owner, from_id) REFERENCES nodes (owner, id) ON DELETE CASCADE,
    FOREIGN KEY (owner, to_id) REFERENCES nodes (owner, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS edges_in ON edges (owner, to_id, type, from_id);
CREATE INDEX IF NOT EXISTS edges_type ON edges (owner, type, id);

-- Viewer sign-in (auth.py). Times are Unix seconds.
CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    uid         TEXT NOT NULL,
    email       TEXT NOT NULL,
    name        TEXT,
    picture     TEXT,
    created_at  DOUBLE PRECISION NOT NULL,
    expires_at  DOUBLE PRECISION NOT NULL
);

-- Agent sign-in (oauth.py). Codes and tokens are stored hashed.
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id   TEXT PRIMARY KEY,
    info        TEXT NOT NULL,
    created_at  DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_requests (
    id          TEXT PRIMARY KEY,
    client_id   TEXT NOT NULL,
    params      TEXT NOT NULL,
    expires_at  DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash   TEXT PRIMARY KEY,
    client_id   TEXT NOT NULL,
    uid         TEXT NOT NULL,
    params      TEXT NOT NULL,
    expires_at  DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash  TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    grant_id    TEXT NOT NULL,
    client_id   TEXT NOT NULL,
    uid         TEXT NOT NULL,
    scopes      TEXT NOT NULL,
    resource    TEXT,
    created_at  DOUBLE PRECISION NOT NULL,
    expires_at  DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS oauth_tokens_grant ON oauth_tokens (grant_id);
-- One row per connected app per person: what "Connected apps" lists.
CREATE TABLE IF NOT EXISTS oauth_grants (
    grant_id    TEXT PRIMARY KEY,
    client_id   TEXT NOT NULL,
    uid         TEXT NOT NULL,
    created_at  DOUBLE PRECISION NOT NULL,
    last_used   DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS oauth_grants_uid ON oauth_grants (uid);
-- What the person calls a connection ("Work laptop"); kept beside the grant
-- so databases made before it needed no change to oauth_grants.
CREATE TABLE IF NOT EXISTS oauth_grant_names (
    grant_id    TEXT PRIMARY KEY,
    name        TEXT NOT NULL
);
"""


_CHANGES = """
-- What changed in whose memory, numbered, so a viewer fetches only that.
CREATE TABLE IF NOT EXISTS changes (
    seq      {seq},
    owner    TEXT NOT NULL,
    kind     TEXT NOT NULL,
    item_id  TEXT NOT NULL,
    op       TEXT NOT NULL,
    at       DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS changes_owner ON changes (owner, seq);
"""

_VECTORS = """
-- Each memory's text as numbers (embeddings.py), for search by meaning.
-- Regenerable: deleted with the memory, or when its text changes.
CREATE TABLE IF NOT EXISTS memory_vectors (
    owner      TEXT NOT NULL,
    node_id    TEXT NOT NULL,
    model      TEXT NOT NULL,
    embedding  {vector} NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner, node_id),
    FOREIGN KEY (owner, node_id) REFERENCES nodes (owner, id) ON DELETE CASCADE
);
"""

_SUMMARIES = """
-- Written summaries (summaries.py); stale once the fingerprint stops matching.
CREATE TABLE IF NOT EXISTS summaries (
    owner        TEXT NOT NULL,
    key          TEXT NOT NULL,
    body         TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    model        TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (owner, key)
);
-- What each was written from, so forgetting a memory removes it.
CREATE TABLE IF NOT EXISTS summary_sources (
    owner    TEXT NOT NULL,
    key      TEXT NOT NULL,
    node_id  TEXT NOT NULL,
    PRIMARY KEY (owner, key, node_id),
    FOREIGN KEY (owner, key) REFERENCES summaries (owner, key) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS summary_sources_node ON summary_sources (owner, node_id);
"""

SQLITE_SCHEMA = (
    _graph_tables("")
    + _CHANGES.format(seq="INTEGER PRIMARY KEY AUTOINCREMENT")
    + _VECTORS.format(vector="BLOB")
    + _SUMMARIES
    + """
CREATE VIRTUAL TABLE IF NOT EXISTS node_text USING fts5 (
    owner UNINDEXED, node_id UNINDEXED, label, aliases, summary, content
);
"""
)

# Postgres uses English stemming and weights names above content.
PG_SCHEMA = (
    "CREATE EXTENSION IF NOT EXISTS vector;\n"
    + _graph_tables(""",
    tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', label), 'A')
        || setweight(to_tsvector('english', aliases), 'A')
        || setweight(to_tsvector('english', coalesce(summary, '')), 'B')
        || setweight(to_tsvector('english', coalesce(content, '')), 'C')
    ) STORED""")
    + _CHANGES.format(seq="BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY")
    + _VECTORS.format(vector="halfvec(512)")
    + _SUMMARIES
    + """
CREATE INDEX IF NOT EXISTS nodes_tsv ON nodes USING gin (tsv);
"""
)


@lru_cache(maxsize=512)
def _pg_sql(sql: str) -> str:
    # psycopg uses %s; a literal % must be doubled.
    return sql.replace("%", "%%").replace("?", "%s")


class Conn:
    """A connection inside a transaction, speaking `?` placeholders.

    row = await db.one("SELECT ...", args)     one row or None
    rows = await db.all("SELECT ...", args)    every row
    n = await db.run("UPDATE ...", args)       rows affected
    await db.many("INSERT ...", rows)
    """

    def __init__(self, raw, kind: str):
        self.raw = raw
        self.kind = kind

    async def _cursor(self, sql: str, args):
        if self.kind == "postgres":
            return await self.raw.execute(_pg_sql(sql), args)
        return await self.raw.execute(sql, args)

    async def one(self, sql: str, args=()):
        cur = await self._cursor(sql, args)
        return await cur.fetchone()

    async def all(self, sql: str, args=()) -> list:
        cur = await self._cursor(sql, args)
        return list(await cur.fetchall())

    async def run(self, sql: str, args=()) -> int:
        cur = await self._cursor(sql, args)
        return cur.rowcount

    async def many(self, sql: str, rows) -> None:
        rows = list(rows)
        if not rows:
            return
        if self.kind == "postgres":
            async with self.raw.cursor() as cur:
                await cur.executemany(_pg_sql(sql), rows)
        else:
            await self.raw.executemany(sql, rows)


# The transaction this task is in, so a nested call joins it.
_current: ContextVar[tuple[Database, Conn] | None] = ContextVar("open_memory_tx", default=None)


class Database:
    kind: str

    def __init__(self) -> None:
        self._owner_locks: dict[str, asyncio.Lock] = {}
        self._opened = False
        self._open_lock: asyncio.Lock | None = None

    async def open(self) -> None:
        """Connect and create the schema. Called on first use, inside the
        event loop that will use the connections."""
        if self._opened:
            return
        if self._open_lock is None:
            self._open_lock = asyncio.Lock()
        async with self._open_lock:
            if not self._opened:
                await self._open()
                self._opened = True

    @asynccontextmanager
    async def tx(self, write: bool = True) -> AsyncIterator[Conn]:
        """One transaction. A nested call in the same task joins the outer one."""
        outer = _current.get()
        if outer is not None and outer[0] is self:
            yield outer[1]
            return
        await self.open()
        async with self._begin(write) as raw:
            conn = Conn(raw, self.kind)
            token = _current.set((self, conn))
            try:
                yield conn
            finally:
                _current.reset(token)

    @asynccontextmanager
    async def owner_turn(self, owner: str) -> AsyncIterator[None]:
        """One write at a time per memory, queued in this process (Postgres;
        SQLite's single connection already takes turns). A call nested in a
        transaction already has its turn."""
        if self.kind != "postgres" or _current.get() is not None:
            yield
            return
        lock = self._owner_locks.setdefault(owner, asyncio.Lock())
        async with lock:
            yield
        if not lock.locked() and not lock._waiters:  # don't keep a lock per user forever
            self._owner_locks.pop(owner, None)

    async def ping(self) -> None:
        async with self.tx(write=False) as db:
            await db.one("SELECT 1")


class SqliteDatabase(Database):
    kind = "sqlite"

    def __init__(self, path: str | Path = ":memory:"):
        super().__init__()
        if str(path) != ":memory:":
            path = Path(path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = None
        self._lock: asyncio.Lock | None = None

    async def _open(self) -> None:
        import aiosqlite

        self._lock = asyncio.Lock()
        self._db = await aiosqlite.connect(self.path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        await self._db.execute("PRAGMA foreign_keys = ON")
        await self._db.execute("PRAGMA journal_mode = WAL")
        await self._db.execute("PRAGMA busy_timeout = 5000")
        await self._db.executescript(SQLITE_SCHEMA)

    @asynccontextmanager
    async def _begin(self, write: bool):
        async with self._lock:
            # Acquire the write lock up front to avoid mid-transaction contention.
            await self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self._db
            except BaseException:
                await self._db.execute("ROLLBACK")
                raise
            await self._db.execute("COMMIT")

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None
        self._opened = False


class PostgresDatabase(Database):
    kind = "postgres"

    def __init__(self, url: str):
        super().__init__()
        self.url = url
        self._pool = None

    async def _open(self) -> None:
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        # Check idle connections; disable prepared statements for PgBouncer.
        self._pool = AsyncConnectionPool(
            self.url,
            min_size=1,
            max_size=10,
            max_idle=300,
            kwargs={"row_factory": dict_row, "prepare_threshold": None},
            check=AsyncConnectionPool.check_connection,
            open=False,
            name="open-memory",
        )
        await self._pool.open()
        async with self._pool.connection() as conn:
            # One server at a time creates the schema.
            await conn.execute("SELECT pg_advisory_xact_lock(4206900)")
            await conn.execute(PG_SCHEMA)

    @asynccontextmanager
    async def _begin(self, write: bool):
        async with self._pool.connection() as conn, conn.transaction():
            yield conn

    async def close(self) -> None:
        self._opened = False
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


def open_database(target: str | Path) -> Database:
    text = str(target)
    if text.startswith(("postgres://", "postgresql://")):
        return PostgresDatabase(text)
    return SqliteDatabase(target)


def describe(db: Database) -> str:
    """Where the data is, for start-up messages; never the password."""
    if db.kind == "postgres":
        from urllib.parse import urlparse

        u = urlparse(db.url)
        return f"postgres {u.hostname}{u.path}"
    return f"sqlite {db.path}"
