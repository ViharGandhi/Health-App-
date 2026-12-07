"""backend/sync/worker.py (ports of pulse's worker.test.ts cases), the advisory lock, the sync endpoints and the
sign-in's Postgres grant copy. No network; Postgres only where a test takes the `pg` fixture."""
import threading
import time
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sync import worker as worker_mod
from sync.oauth import GoogleError, SCOPES
from sync.worker import FRESH_MS, LIVE_MS, Worker, sync_and_wait, with_user_lock


class FakeSource:
    def __init__(self):
        self.pulls, self.live_pulls = [], []
        self.changed, self.error, self.live_error = False, None, None
        self.block = None
        self.delay = 0.01
        self._mutex = threading.Lock()
        self.active = self.peak = 0

    def pull(self, db, user_id):
        with self._mutex:
            self.pulls.append(user_id)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.block is not None:
                assert self.block.wait(5)
            else:
                time.sleep(self.delay)
            if self.error is not None:
                raise self.error
            return {'changed': self.changed}
        finally:
            with self._mutex:
                self.active -= 1

    def pull_heart_rate(self, db, user_id):
        self.live_pulls.append(user_id)
        if self.live_error is not None:
            raise self.live_error


class Clock:
    def __init__(self):
        self.t = 1_000_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def made():
    workers = []

    def make(**kw):
        source, clock, recomputed = FakeSource(), kw.pop('clock', None) or Clock(), []
        w = Worker('test', source, lambda db, u, changed: recomputed.append((u, changed)), kw.pop('users', lambda: []),
                   clock=clock, interval_ms=3_600_000, **kw)
        workers.append(w)
        return w, source, clock, recomputed
    yield make
    for w in workers:
        w.stop()


def test_request_sync_before_start_does_nothing_and_start_twice_starts_one_loop(made):
    calls = []
    w, source, _, _ = made(users=lambda: calls.append(1) or [])
    assert w.request_sync(1) is None and source.pulls == []
    w.start()
    w.start()
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    assert calls == [1]


def test_the_changed_flag_reaches_recompute_and_pull_false_skips_the_source(made):
    w, source, _, recomputed = made()
    w.start()
    source.changed = True
    w.request_sync(1).result(5)
    w.request_sync(2, force=True, pull=False).result(5)
    assert source.pulls == [1] and recomputed == [(1, True), (2, False)]


def test_the_five_minute_gate_is_per_user_on_the_last_finished_run_and_force_skips_it(made):
    w, source, clock, _ = made()
    w.start()
    w.request_sync(1).result(5)
    clock.t += 2 * 60_000
    assert w.request_sync(1) is None
    w.request_sync(2).result(5)  # another user is not gated
    clock.t += FRESH_MS
    w.request_sync(1).result(5)
    clock.t += 60_000
    w.request_sync(1, force=True).result(5)
    assert source.pulls == [1, 2, 1, 1]


def test_a_request_during_a_run_starts_nothing_but_force_queues_one_more_run(made):
    w, source, _, _ = made()
    w.start()
    source.block = threading.Event()
    first = w.request_sync(1)
    deadline = time.time() + 2
    while not source.pulls and time.time() < deadline:
        time.sleep(0.01)
    assert w.request_sync(1) is None and w.request_sync(1, force=True) is None and w.request_sync(1, force=True) is None
    source.block.set()
    first.result(5)
    assert source.pulls == [1, 1] and not w.is_running(1)


def test_a_cycle_runs_every_user_once_a_few_at_a_time(made):
    w, source, _, _ = made(users=lambda: [1, 2, 3, 4, 5, 6, 7, 8, 9])
    source.delay = 0.1
    w.cycle()
    assert sorted(source.pulls) == list(range(1, 10)) and 1 < source.peak <= worker_mod.CYCLE_CONCURRENCY


def test_a_user_whose_lock_is_held_elsewhere_is_skipped_not_failed(made):
    w, source, _, _ = made(lock=lambda user_id, fn: False)
    w.start()
    w.request_sync(1).result(5)
    state = w.state_of(1)
    assert source.pulls == [] and state['last_error'] is None and state['last_success_at'] is None
    assert state['last_run_at'] is not None


def test_a_failed_run_records_a_safe_error_and_the_next_one_still_runs(made):
    w, source, clock, _ = made()
    w.start()
    source.error = GoogleError('http_503', 503, 'sleep')
    w.request_sync(1).result(5)
    assert w.state_of(1)['last_error'] == '[google] sleep: http_503 (HTTP 503)'
    source.error = ValueError('row (7, 61.5) failed')  # a database error can quote values: only its type is kept
    w.request_sync(1, force=True).result(5)
    assert w.state_of(1)['last_error'] == 'ValueError'
    source.error = None
    w.request_sync(1, force=True).result(5)
    assert w.state_of(1)['last_error'] is None and len(source.pulls) == 3


def test_live_heart_rate_runs_once_a_minute_and_stops_after_a_429_until_the_next_full_run(made):
    w, source, clock, _ = made()
    w.start()
    w.pull_heart_rate(1)
    w.pull_heart_rate(1)
    assert source.live_pulls == [1]
    clock.t += LIVE_MS
    source.live_error = GoogleError('RESOURCE_EXHAUSTED', 429, 'heart-rate')
    w.pull_heart_rate(1)  # never raises
    clock.t += LIVE_MS
    w.pull_heart_rate(1)
    assert source.live_pulls == [1, 1]
    w.request_sync(1, force=True).result(5)
    source.live_error = RuntimeError('other')
    w.pull_heart_rate(1)
    clock.t += LIVE_MS
    w.pull_heart_rate(1)  # another failure only waits out the minute
    assert source.live_pulls == [1, 1, 1, 1]


def test_sync_and_wait_returns_after_the_forced_run_with_its_error(made):
    assert sync_and_wait(1, worker=None) == {'ok': False, 'error': 'The sync worker isn’t running'}
    w, source, clock, _ = made()
    w.start()

    def fast(seconds):
        time.sleep(0.005)
        clock.t += 1  # each finished run gets its own last_run_at; the wait never times out here
    assert sync_and_wait(1, worker=w, sleep=fast) == {'ok': True, 'error': None, 'changed': False}
    source.changed = True
    assert sync_and_wait(1, worker=w, sleep=fast) == {'ok': True, 'error': None, 'changed': True}
    assert w.state_of(1)['last_changed_at'] == w.state_of(1)['last_success_at']
    source.error = GoogleError('http_503', 503, 'sleep')
    assert sync_and_wait(1, worker=w, sleep=fast) == {'ok': False, 'error': '[google] sleep: http_503 (HTTP 503)',
                                                      'changed': False}


def test_with_user_lock_takes_and_releases_a_lock_another_session_cannot_take(pg, pg_url):
    import psycopg
    with psycopg.connect(pg_url, autocommit=True) as other:
        seen = []

        def body(conn):
            seen.append(conn)
            assert other.execute('SELECT pg_try_advisory_lock(%s::int, 5)', (worker_mod.LOCK_KEY,)).fetchone()[0] is False
        assert with_user_lock(pg, 5, body) is True and seen == [pg]
        assert other.execute('SELECT pg_try_advisory_lock(%s::int, 5)', (worker_mod.LOCK_KEY,)).fetchone()[0] is True
        assert with_user_lock(pg, 5, lambda conn: seen.append('ran')) is False and seen == [pg]
        other.execute('SELECT pg_advisory_unlock(%s::int, 5)', (worker_mod.LOCK_KEY,))


def test_the_worker_is_off_in_tests_and_without_credentials(monkeypatch):
    assert worker_mod.flag_on() is False and worker_mod.enabled() is False and worker_mod.start_worker() is None
    monkeypatch.setenv('SYNC_WORKER', '1')
    monkeypatch.delenv('GOOGLE_CLIENT_ID', raising=False)
    assert worker_mod.enabled() is False


# --- Endpoints -------------------------------------------------------------------------------------

def api_client(health_user_id='h1'):
    from auth import COOKIE_NAME, _sign
    from sync.api import router
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    if health_user_id:
        client.cookies.set(COOKIE_NAME, _sign({'health_user_id': health_user_id}))
    return client


def test_sync_endpoints_need_a_session_and_a_running_worker():
    assert api_client(None).post('/api/sync').status_code == 503
    with patch('sync.worker._worker', object()):
        assert api_client(None).post('/api/sync').status_code == 401
        assert api_client(None).get('/api/sync/status').status_code == 401
    assert api_client().get('/api/sync/status').json()['enabled'] is False


def test_sync_now_and_status_for_the_signed_in_user(made):
    w, source, _, _ = made(clock=lambda: time.time() * 1000)  # Sync now polls real time
    w.start()
    rows = {'connected': True, 'revoked': False, 'missing_scopes': [],
            'types': [{'type': 'sleep', 'backfill_days_done': 30, 'backfill_days_total': 180}]}
    with patch('sync.worker._worker', w), patch('sync.api._user_id', return_value=7), \
            patch('sync.api._status_rows', return_value=rows):
        status = api_client().get('/api/sync/status').json()
        assert status['enabled'] and status['types'][0]['backfill_days_done'] == 30
        deadline = time.time() + 2
        while w.is_running(7) and time.time() < deadline:
            time.sleep(0.01)
        assert source.pulls == [7]  # the on-open sync
        assert api_client().post('/api/sync').json() == {'ok': True, 'error': None, 'changed': False}
        assert source.pulls == [7, 7]
    with patch('sync.worker._worker', w), patch('sync.api._user_id', return_value=None):
        assert api_client().post('/api/sync').status_code == 409


# --- Sign-in --------------------------------------------------------------------------------------

def test_sign_in_asks_for_offline_access_with_consent_and_pulses_scopes():
    from auth import router
    app = FastAPI()
    app.include_router(router)
    with patch('auth.CLIENT_ID', 'client'), patch('auth.CLIENT_SECRET', 'secret'):
        location = TestClient(app).get('/api/auth/login', follow_redirects=False).headers['location']
    query = parse_qs(urlparse(location).query)
    assert query['access_type'] == ['offline'] and query['prompt'] == ['consent']
    assert query['scope'][0].split() == ['openid', 'email', 'profile', *SCOPES]


def test_the_sign_in_callback_stores_the_grant_in_postgres_and_starts_a_forced_sync(pg, monkeypatch):
    from cryptography.fernet import Fernet
    from auth import router
    monkeypatch.setenv('HEALTH_CREDENTIAL_KEY', Fernet.generate_key().decode())
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    with patch('auth.CLIENT_ID', 'client'), patch('auth.CLIENT_SECRET', 'secret'):
        location = client.get('/api/auth/login', follow_redirects=False).headers['location']
    state = parse_qs(urlparse(location).query)['state'][0]

    def respond(request):
        if request.url.path == '/token':
            body = {'access_token': 'access', 'refresh_token': 'refresh', 'expires_in': 3600}
        elif request.url.path.endswith('/identity'):
            body = {'healthUserId': 'hu-55'}
        else:
            body = {'email': 'me@example.test', 'name': 'Me'}
        return httpx.Response(200, json=body)

    @contextmanager
    def connection():
        yield pg

    class Pool:
        def connection(self):
            return connection()
    forced = []
    original = httpx.AsyncClient
    with patch('auth.httpx.AsyncClient', side_effect=lambda: original(transport=httpx.MockTransport(respond))), \
            patch('sync.worker.enabled', return_value=True), patch('pg.db.pool', return_value=Pool()), \
            patch('sync.worker.request_sync', side_effect=lambda u, force=False, pull=True: forced.append((u, force))):
        result = client.get(f'/api/auth/callback?code=c&state={state}', follow_redirects=False)
    assert result.headers['location'].endswith('/?connected=true')
    user_id, email = pg.execute("SELECT user_id, email FROM users WHERE google_health_user_id = 'hu-55'").fetchone()
    assert email == 'me@example.test' and forced == [(user_id, True)]
    enc = pg.execute('SELECT access_token_enc FROM oauth_tokens WHERE user_id = %s', (user_id,)).fetchone()[0]
    assert b'access' not in bytes(enc)
