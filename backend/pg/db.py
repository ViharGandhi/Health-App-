"""Postgres connections (psycopg 3) from DATABASE_URL.

Phase 1: nothing in the app uses this yet. The URL contains a password, so it is
never logged or printed.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import threading

from dotenv import dotenv_values

ENV_FILE = Path(__file__).resolve().parent.parent / '.env'

_pool = None
_pool_lock = threading.Lock()


def database_url() -> str:
    """DATABASE_URL from the environment, else from backend/.env (without changing os.environ)."""
    url = os.environ.get('DATABASE_URL')
    if not url and ENV_FILE.is_file():
        url = dotenv_values(ENV_FILE).get('DATABASE_URL')
    if not url:
        raise RuntimeError('DATABASE_URL is not set (environment or backend/.env)')
    return url


def pool():
    """The process-wide connection pool, created and opened on first use."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                from psycopg_pool import ConnectionPool
                created = ConnectionPool(database_url(), min_size=1, max_size=5, open=False, name='ojas')
                created.open()
                _pool = created
    return _pool


@contextmanager
def transaction():
    """A pooled connection inside one transaction: committed on success, rolled back on error."""
    with pool().connection() as conn:
        with conn.transaction():
            yield conn


def close_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.close()
            _pool = None
