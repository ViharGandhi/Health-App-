"""Test helpers: serve a HealthReader to main's endpoints without Postgres.

`serve_reader(client)` makes the signed-in request's PostgresHealthClient be `client` (an in-memory HealthReader
whose `_points` / `get_daily_steps` tests replace), with no saved profile. Combine with a patched `main._get_token`.
"""
from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def serve_reader(client, user_id: int = 1):
    with patch('main.PostgresHealthClient', return_value=client), patch('main._postgres_user', return_value=user_id), \
            patch('main._stored_profile', return_value=None):
        yield client
