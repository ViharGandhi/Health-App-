"""The production commit path: a pull on an autocommit connection (as the worker runs it, holding the user's advisory
lock) commits each chunk with its cursor, so an interrupted backfill is visible to other sessions and resumes.

Unlike the other Postgres tests this one commits to ojas_test, so it removes its user in a `finally`."""
import psycopg
import pytest

from sync.oauth import Google, save_login_grant
from sync.sync import BACKFILL_DAYS, GoogleSource
from sync.worker import with_user_lock
from sync_testing import NOW_MS, TZ, Clock, json_response
from test_sync_store import seeded_fake


@pytest.fixture
def committed(pg_url, monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv('HEALTH_CREDENTIAL_KEY', Fernet.generate_key().decode())
    with psycopg.connect(pg_url, autocommit=True) as work, psycopg.connect(pg_url, autocommit=True) as other:
        user = save_login_grant(work, 'commit-path-user', {'access_token': 'at-1', 'refresh_token': 'rt-1',
                                                           'expires_in': 3600}, now=lambda: NOW_MS)
        try:
            yield work, other, user
        finally:
            work.execute('DELETE FROM users WHERE user_id = %s', (user,))


def test_an_interrupted_backfill_is_committed_chunk_by_chunk_and_resumes(committed):
    work, other, user = committed
    fake, clock = seeded_fake(), Clock()
    calls = []

    def fail_after_40_days(request):
        if '/heart-rate/' in request.url.path:
            calls.append(request)
            if len(calls) > 40:
                return json_response({'error': {'status': 'PERMISSION_DENIED'}}, 403)
        return None
    fake.intercept = fail_after_40_days
    src = GoogleSource(Google('cid', 'csecret'), TZ, http=fake.client(), sleep=clock.sleep, now=clock.now)
    assert with_user_lock(work, user, lambda conn: src.pull(conn, user)) is True
    # Another session sees the committed rows and the cursor of the interrupted job.
    assert other.execute("SELECT backfill_days_done FROM sync_state WHERE user_id = %s AND data_type = 'heart-rate'",
                         (user,)).fetchone()[0] == 40
    assert other.execute('SELECT count(*) FROM sleep_sessions WHERE user_id = %s', (user,)).fetchone()[0] == 1
    assert other.execute('SELECT count(*) FROM hr_days WHERE user_id = %s', (user,)).fetchone()[0] == 0  # HR is recent
    assert work.info.transaction_status == psycopg.pq.TransactionStatus.IDLE  # nothing left open
    fake.intercept = None
    with_user_lock(work, user, lambda conn: src.pull(conn, user))
    assert other.execute("SELECT backfill_days_done, last_error FROM sync_state WHERE user_id = %s AND data_type = 'heart-rate'",
                         (user,)).fetchone() == (BACKFILL_DAYS, None)
    assert other.execute('SELECT count(*) FROM hr_days WHERE user_id = %s', (user,)).fetchone()[0] > 0
    assert other.execute('SELECT count(*) FROM sleep_rhr WHERE user_id = %s', (user,)).fetchone()[0] == 1
