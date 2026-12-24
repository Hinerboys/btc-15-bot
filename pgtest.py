"""Test helper (not a test module): a throwaway PostgreSQL for the tests that run real SQL.

Point TEST_DATABASE_URL at any server you can write to, or `pip install pgserver` (a private PostgreSQL that needs no
setup); otherwise those tests are skipped, never faked. Every test gets its own schema, dropped afterwards, and
DATABASE_URL is pointed at it so store.connect() works unchanged. Import the fixtures into a test module:

    from pgtest import db_url, conn  # noqa: F401
"""
import atexit
import os
import tempfile
import uuid

import psycopg2
import pytest
from psycopg2.extensions import make_dsn

_server = None


def _base_url():
    global _server
    url = os.getenv("TEST_DATABASE_URL")
    if url:
        return url
    try:
        import pgserver
    except ImportError:
        return None
    if _server is None:
        _server = pgserver.get_server(os.path.join(tempfile.gettempdir(), "btc15_test_pg"), cleanup_mode="stop")
        atexit.register(_server.cleanup)
    return _server.get_uri()


@pytest.fixture
def db_url(monkeypatch):
    base = _base_url()
    if base is None:
        pytest.skip("no PostgreSQL: set TEST_DATABASE_URL or pip install pgserver")
    schema = "t_" + uuid.uuid4().hex[:12]
    admin = psycopg2.connect(base)
    admin.autocommit = True
    admin.cursor().execute("CREATE SCHEMA %s" % schema)
    url = make_dsn(base, options="-csearch_path=%s" % schema)
    monkeypatch.setenv("DATABASE_URL", url)
    try:
        yield url
    finally:
        admin.cursor().execute("DROP SCHEMA %s CASCADE" % schema)
        admin.close()


@pytest.fixture
def conn(db_url):
    """A connection to the empty test schema (init() not yet run)."""
    import store
    connection = store.connect()
    try:
        yield connection
    finally:
        connection.close()
