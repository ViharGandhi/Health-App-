"""Postgres fixtures: a separate `ojas_test` database, migrated once, rolled back per test.

Uses the server and credentials of DATABASE_URL. Tests that need Postgres are
skipped (never failed) when DATABASE_URL is missing or the server is unreachable.
psycopg is imported lazily so the rest of the suite never depends on it.
"""
import pytest

TEST_DATABASE = 'ojas_test'


@pytest.fixture(scope='session')
def pg_url():
    psycopg = pytest.importorskip('psycopg')
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from pg import migrate
    from pg.db import database_url

    try:
        base = database_url()
    except RuntimeError:
        pytest.skip('DATABASE_URL is not set; Postgres tests skipped')
    url = make_conninfo(base, dbname=TEST_DATABASE)
    if conninfo_to_dict(url).get('dbname') != TEST_DATABASE:
        raise AssertionError('Refusing to use a database other than ojas_test')
    try:
        admin = psycopg.connect(base, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError:
        # The message can name host and user; keep the reason generic.
        pytest.skip('Postgres server unreachable; Postgres tests skipped')
    with admin:
        if not admin.execute('SELECT 1 FROM pg_database WHERE datname = %s', (TEST_DATABASE,)).fetchone():
            admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(TEST_DATABASE)))
    with psycopg.connect(url, autocommit=True, connect_timeout=3) as conn:
        if conn.info.dbname != TEST_DATABASE:
            raise AssertionError('Refusing to reset a database other than ojas_test')
        # Start empty so migrations are always tested from scratch.
        conn.execute('DROP SCHEMA IF EXISTS public CASCADE')
        conn.execute('CREATE SCHEMA public')
    migrate.apply(url)
    return url


@pytest.fixture
def pg(pg_url):
    """A connection inside a transaction that is always rolled back."""
    import psycopg
    with psycopg.connect(pg_url, connect_timeout=3) as conn:
        with conn.transaction(force_rollback=True):
            yield conn
