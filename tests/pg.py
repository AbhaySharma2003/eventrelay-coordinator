"""One throwaway Postgres schema per test run, emptied before each test.

The tests talk to the database in EVENTRELAY_DATABASE_URL (.env), but only
inside their own schema (``er_test_<random>``), built from supabase/migrations
and dropped when the run ends. Without the variable these tests are skipped,
with the reason shown in ``-v`` output.
"""

import atexit
import secrets
import threading
import time
import unittest

from psycopg import sql
import psycopg

from eventrelay import db
from eventrelay.store import EventStore

_lock = threading.Lock()
_database = None


def test_database():
    """(url, schema) of this run's scratch schema, created on first use."""
    global _database
    with _lock:
        if _database is None:
            try:
                url = db.database_url()
            except db.DatabaseNotConfigured as exc:
                raise unittest.SkipTest(str(exc))
            schema = f"er_test_{secrets.token_hex(4)}"
            db.create_schema(url, schema)
            atexit.register(db.drop_schema, url, schema)
            with psycopg.connect(url, autocommit=True, prepare_threshold=None) as conn:
                # Test-only: the append-only event log normally refuses TRUNCATE.
                conn.execute(sql.SQL("ALTER TABLE {}.fact_ticket_event DISABLE TRIGGER fact_ticket_event_no_truncate")
                             .format(sql.Identifier(schema)))
                tables = [row[0] for row in conn.execute(
                    """SELECT tablename FROM pg_tables WHERE schemaname = %s AND tablename <> 'dim_date'""",
                    (schema,))]
            _database = (url, schema, tables)
        return _database[:2]


def empty():
    url, schema = test_database()
    tables = _database[2]
    with psycopg.connect(url, autocommit=True, prepare_threshold=None) as conn:
        conn.execute(sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(
            sql.SQL(", ").join(sql.Identifier(schema, table) for table in tables)))


def fresh_store(now=time.time, **options):
    """A store on an empty database."""
    empty()
    return store_again(now, **options)


def store_again(now=time.time, **options):
    """Another store on the same data, as if the app restarted."""
    url, schema = test_database()
    return EventStore(url, now, schema=schema, **options)
