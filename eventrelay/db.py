"""Postgres (Supabase) connections, and throwaway copies of the schema.

The connection string comes from ``EVENTRELAY_DATABASE_URL`` in ``.env``. Use
the Supabase *session* pooler or a direct connection: the store sets the
``search_path`` once per connection, which a transaction pooler would lose.

``public`` holds real client data. Simulations (``run.py``, the local chat)
and the tests run in a scratch schema built from ``supabase/migrations`` and
dropped afterwards, so they never touch real tickets.
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager
import os
import re
import secrets
import threading
import time
import weakref

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from .settings import ROOT, load_environment

MIGRATIONS = ROOT / "supabase" / "migrations"
_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,40}$")
# Throwaway schemas are the only ones this module creates or drops.
_SCRATCH_NAME = re.compile(r"^er_[a-z0-9_]{1,37}$")
# Anything still naming the real schemas after the rewrite (any case, quoted or not).
_LEFTOVER = re.compile(r'(?i)"?\b(public|private)\b"?\s*\.|\bsearch_path\b[^;\n]*\b(public|private)\b')
_pools: dict[tuple[str, str], ConnectionPool] = {}
_pools_lock = threading.Lock()
_IDLE_CHECK_SECONDS = 10
# A stuck query or an abandoned transaction must not hold the per-client lock forever.
_STATEMENT_TIMEOUT = "30s"
_IDLE_IN_TRANSACTION_TIMEOUT = "60s"
# Scratch schemas are labelled with their creation time, so ones left behind by a
# killed run can be dropped by a later run. Unlabelled schemas are never touched.
_SCRATCH_LABEL = "eventrelay scratch schema, created at unix time "
_STALE_AFTER_SECONDS = 24 * 3600
_returned_at: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


class DatabaseNotConfigured(RuntimeError):
    pass


def database_url() -> str:
    load_environment()
    url = os.environ.get("EVENTRELAY_DATABASE_URL", "").strip()
    if not url:
        raise DatabaseNotConfigured(
            "EVENTRELAY_DATABASE_URL is not set. Add the Supabase session-pooler connection "
            "string to .env (never commit it or paste it in chat).")
    return url


def _check_schema(schema: str) -> str:
    if not _SCHEMA_NAME.match(schema):
        raise ValueError(f"Invalid schema name: {schema!r}")
    return schema


def _check_scratch(schema: str) -> str:
    if not _SCRATCH_NAME.match(schema):
        raise ValueError(f"Refusing to create or drop {schema!r}: only er_* scratch schemas are allowed.")
    return schema


def pool(url: str, schema: str) -> ConnectionPool:
    """One small shared pool per database and schema."""
    _check_schema(schema)
    key = (url, schema)
    with _pools_lock:
        existing = _pools.get(key)
        if existing is not None:
            return existing

        def configure(conn):
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            conn.execute(sql.SQL("SET statement_timeout TO {}").format(sql.Literal(_STATEMENT_TIMEOUT)))
            conn.execute(sql.SQL("SET idle_in_transaction_session_timeout TO {}").format(
                sql.Literal(_IDLE_IN_TRANSACTION_TIMEOUT)))
            conn.commit()

        created = ConnectionPool(url, min_size=1, max_size=4, open=True, timeout=60,
                                 configure=configure, reset=_mark_returned, check=_check_if_idle,
                                 max_idle=_IDLE_CHECK_SECONDS * 6,
                                 kwargs={"row_factory": dict_row, "prepare_threshold": None,
                                         "connect_timeout": 20})
        try:
            created.wait(timeout=30)
        except PoolTimeout:
            created.close(timeout=1)
            # Connect once directly so the real reason (password, host) is shown.
            with psycopg.connect(url, connect_timeout=20, prepare_threshold=None):
                pass
            raise
        _pools[key] = created
        return created


def _mark_returned(conn) -> None:
    _returned_at[conn] = time.monotonic()


def _check_if_idle(conn) -> None:
    """Ping a connection that sat idle before handing it out again.

    The Supabase pooler drops idle connections; without this check the next
    transaction on such a connection fails with "server closed the connection".
    A ping costs a round trip, so recently used connections skip it.
    """
    if time.monotonic() - _returned_at.get(conn, 0.0) > _IDLE_CHECK_SECONDS:
        ConnectionPool.check_connection(conn)


def close_pool(url: str, schema: str) -> None:
    with _pools_lock:
        existing = _pools.pop((url, schema), None)
    if existing is not None:
        existing.close(timeout=1)


@atexit.register
def _close_all() -> None:
    with _pools_lock:
        pools = list(_pools.values())
        _pools.clear()
    for item in pools:
        item.close(timeout=1)


def migration_script(schema: str) -> str:
    """Every migration, in order, with ``public``/``private`` moved to ``schema``.

    Only schema-qualified names and ``schema public|private`` clauses change;
    the ``public`` *role* in grants and revokes is left alone.
    """
    _check_scratch(schema)
    parts = []
    for path in sorted(MIGRATIONS.glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        text = re.sub(r"\bpublic\.", f"{schema}.", text)
        text = re.sub(r"\bprivate\.", f"{schema}_private.", text)
        text = re.sub(r"\bschema(\s+if\s+not\s+exists)?\s+public\b",
                      lambda m: f"schema{m.group(1) or ''} {schema}", text, flags=re.I)
        text = re.sub(r"\bschema(\s+if\s+not\s+exists)?\s+private\b",
                      lambda m: f"schema{m.group(1) or ''} {schema}_private", text, flags=re.I)
        leftover = _LEFTOVER.search(re.sub(r"--[^\n]*", "", text))
        if leftover:
            # Fail closed: a missed reference would run against real client data.
            raise ValueError(f"{path.name}: cannot move {leftover.group(0)!r} into the scratch schema.")
        parts.append(f"-- {path.name}\n{text}")
    return "\n".join(parts)


def stale_scratch_schemas(rows, now: float) -> list[str]:
    """Names from ``(name, comment)`` rows that a run created over a day ago."""
    stale = []
    for name, comment in rows:
        if not _SCRATCH_NAME.match(name) or name.endswith("_private"):
            continue
        if not comment or not comment.startswith(_SCRATCH_LABEL):
            continue
        try:
            created = float(comment[len(_SCRATCH_LABEL):])
        except ValueError:
            continue
        if now - created > _STALE_AFTER_SECONDS:
            stale.append(name)
    return stale


def drop_stale_scratch_schemas(url: str) -> list[str]:
    """Drop scratch schemas left behind by runs that were killed. Best effort."""
    try:
        with psycopg.connect(url, autocommit=True, prepare_threshold=None) as conn:
            rows = conn.execute(
                r"""SELECT nspname, obj_description(oid, 'pg_namespace')
                    FROM pg_namespace WHERE nspname LIKE 'er\_%'""").fetchall()
        stale = stale_scratch_schemas(rows, time.time())
        for name in stale:
            drop_schema(url, name)
        return stale
    except psycopg.Error:
        return []


def create_schema(url: str, schema: str) -> None:
    _check_scratch(schema)
    drop_stale_scratch_schemas(url)
    with psycopg.connect(url, autocommit=False, prepare_threshold=None) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        conn.execute(sql.SQL("COMMENT ON SCHEMA {} IS {}").format(
            sql.Identifier(schema), sql.Literal(f"{_SCRATCH_LABEL}{time.time():.0f}")))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
        conn.execute(migration_script(schema))
        conn.commit()


def drop_schema(url: str, schema: str) -> None:
    _check_scratch(schema)
    close_pool(url, schema)
    with psycopg.connect(url, autocommit=True, prepare_threshold=None) as conn:
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema + "_private")))


@contextmanager
def scratch_schema(prefix: str = "er_scratch"):
    """A private copy of the schema for one simulation run; dropped afterwards."""
    url = database_url()
    schema = f"{prefix}_{secrets.token_hex(4)}"
    create_schema(url, schema)
    try:
        yield url, schema
    finally:
        drop_schema(url, schema)
