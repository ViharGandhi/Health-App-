"""Postgres fixtures: a separate `ojas_test` database, migrated once, rolled back per test.

Uses the server and credentials of DATABASE_URL. Tests that need Postgres are
skipped (never failed) when DATABASE_URL is missing or the server is unreachable.
psycopg is imported lazily so the rest of the suite never depends on it.

Health reads, inputs, profile and results reach Postgres through
pg_source.connection(). Outside the `pg` fixture that fails loudly; with it, the
app uses the test's rolled-back connection. The sync worker, sync API and the
sign-in's grant copy use pg.db.pool() directly and stay off because the root
conftest sets SYNC_WORKER=0 (tests that need them patch the pool).
"""
from contextlib import nullcontext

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


@pytest.fixture(autouse=True)
def no_real_database(monkeypatch):
    import pg_source

    def refuse():
        raise AssertionError('The app reached Postgres outside the pg fixture')
    monkeypatch.setattr(pg_source, 'connection_provider', refuse)


@pytest.fixture
def pg(pg_url, monkeypatch):
    """A connection inside a transaction that is always rolled back; the app's pg_source.connection() uses it."""
    import psycopg
    import pg_source
    with psycopg.connect(pg_url, connect_timeout=3) as conn:
        with conn.transaction(force_rollback=True):
            monkeypatch.setattr(pg_source, 'connection_provider', lambda: nullcontext(conn))
            yield conn


@pytest.fixture
def pulse_store_stub(monkeypatch):
    """For tests whose fake (non-Postgres) clients reach the pulse features: no stored sleep, SRI, streak or stress
    days, i.e. pulse's defaults (an 8.0 h need, no debt). The real path is tested in test_pulse_days.py."""
    import pulse_days
    import pulse_scoring

    async def sleep_debt(client, day, age):
        return pulse_scoring.sleep_debt([], day, age)

    async def nothing(*args, **kwargs):
        return {}

    async def no_streak(*args, **kwargs):
        return None
    monkeypatch.setattr(pulse_days, 'sleep_debt', sleep_debt)
    monkeypatch.setattr(pulse_days, 'sri_by_day', nothing)
    monkeypatch.setattr(pulse_days, 'load', nothing)
    monkeypatch.setattr(pulse_days, 'wear_streak', no_streak)
