"""Endpoints with DATA_BACKEND=postgres: a signed-in account with a Postgres grant reads ojas_test, never Google
(outbound HTTP is blocked by the test session), without page snapshots; demo mode and the legacy flag unchanged."""
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import main
import pg_source
import strain_days
from sync.sync import set_state
from test_pg_source import DAYS, TZ, build_points, lm, store

HEADERS = {'x-user-date': DAYS[-1].isoformat(), 'x-user-timezone': TZ, 'x-user-age': '30', 'x-user-sex': 'm'}


@pytest.fixture
def app_client(pg, tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_BACKEND', 'postgres')
    monkeypatch.setenv('HEALTH_DATA_DB_PATH', str(tmp_path / 'health_cache.sqlite3'))
    monkeypatch.setenv('HEALTH_DB_PATH', str(tmp_path / 'health.sqlite3'))
    monkeypatch.setattr(pg_source, 'connection_provider', lambda: nullcontext(pg))
    strain_days._recent.clear()
    user = pg.execute("INSERT INTO users (google_health_user_id, time_zone) VALUES ('health-1', %s) RETURNING user_id",
                      (TZ,)).fetchone()[0]
    pg.execute("INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) "
               "VALUES (%s, '\\x00', 'k', now())", (user,))
    points, steps = build_points()
    store(pg, user, points, steps)
    with patch('main.get_session', return_value={'health_user_id': 'health-1'}), \
            patch('main._get_token', AsyncMock(return_value='token')), TestClient(main.app) as client:
        yield client, user, points


def test_scored_endpoints_read_postgres_without_google_or_page_snapshots(pg, app_client):
    client, user, points = app_client
    for path in ('/api/recovery', '/api/strain', '/api/sleep', '/api/dashboard', '/api/strain/analytics',
                 '/api/home/metrics', '/api/health', '/api/sleep/analytics', '/api/stress', '/api/training-load',
                 '/api/sleep/heart-rate', '/api/sleep/consistency/score', '/api/health/heart-rate'):
        response = client.get(path, headers=HEADERS)
        assert response.status_code == 200, (path, response.text)
        assert 'X-Data-Cache' not in response.headers, path
        assert response.headers['X-Google-Requests'] == '0', path
    recovery = client.get('/api/recovery', headers=HEADERS).json()
    hrv = points['daily-heart-rate-variability'][-1]['dailyHeartRateVariability']
    assert recovery['is_mock'] is False and recovery['today_hrv'] == hrv['averageHeartRateVariabilityMilliseconds']
    strain = client.get('/api/strain', params={'date': DAYS[3].isoformat()}, headers=HEADERS).json()
    assert strain['mode'] == 'connected' and strain['sample_count'] > 0 and strain['strain'] is not None
    sleep = client.get('/api/sleep', headers=HEADERS).json()
    assert sleep['is_mock'] is False and sleep['total_sleep_hours'] > 0
    beat = client.get('/api/health/heart-rate', headers={**HEADERS, 'x-user-date': DAYS[2].isoformat()}).json()
    assert beat['daily_sample_count'] == 2880
    # Without sync cursors no past day is finalized.
    assert pg.execute('SELECT count(*) FROM strain_days WHERE user_id = %s', (user,)).fetchone()[0] == 0


def test_strain_reads_finalize_past_days_once_their_heart_rate_is_synced(pg, app_client):
    client, user, _ = app_client
    for key in ('heart-rate', 'exercise'):
        set_state(pg, user, key, synced_through=lm(DAYS[-1]))
    set_state(pg, user, 'sleep-rhr', last_success_at=lm(DAYS[-1]))
    first = client.get('/api/strain', params={'date': DAYS[3].isoformat()}, headers=HEADERS).json()
    finalized = [d for (d,) in pg.execute('SELECT day FROM strain_days WHERE user_id = %s AND finalized ORDER BY day',
                                          (user,))]
    # Days with heart rate that ended before the newest stored sample (the 6th fixture day's midnight).
    assert finalized == DAYS[:4]
    # A later read with another max HR keeps the finalized day.
    again = client.get('/api/strain', params={'date': DAYS[3].isoformat()}, headers={**HEADERS, 'x-user-max-hr': '190'})
    assert again.json()['strain'] == first['strain'] and again.json()['params'] == first['params']


def test_sync_status_and_refresh_use_the_worker_not_google(pg, app_client):
    client, user, _ = app_client
    set_state(pg, user, 'sleep', last_success_at=lm(DAYS[-1]))
    status = client.get('/api/data/status', headers=HEADERS).json()
    assert status['stored_ranges'] == 1 and status['last_synced_at'].startswith('2026-09-')
    with patch('sync.worker.request_sync') as request_sync:
        synced = client.post('/api/data/sync', params={'session': 'tab-1'}, headers=HEADERS).json()
        assert synced['synced'] is False and request_sync.call_args.args == (user,)
        assert client.post('/api/data/refresh', headers=HEADERS).json() == {'refresh_requested': True}
        assert request_sync.call_args.kwargs == {'force': True}


def test_legacy_flag_and_accounts_without_a_grant_keep_the_legacy_client(pg, app_client, monkeypatch):
    client, user, _ = app_client
    with patch('main._postgres_client', side_effect=AssertionError('postgres selected')):
        monkeypatch.setenv('DATA_BACKEND', 'legacy')
        assert client.get('/api/data/status', headers=HEADERS).status_code == 200
        monkeypatch.setenv('DATA_BACKEND', 'postgres')
        pg.execute('UPDATE oauth_tokens SET revoked_at = now() WHERE user_id = %s', (user,))
        assert client.get('/api/data/status', headers=HEADERS).status_code == 200


def test_demo_mode_is_unchanged(pg, app_client):
    client, _, _ = app_client
    with patch('main.get_session', return_value=None), patch('main._get_token', AsyncMock(return_value=None)), \
            patch('main._postgres_user', side_effect=AssertionError('postgres')):
        for path in ('/api/recovery', '/api/strain', '/api/dashboard'):
            response = client.get(path, headers=HEADERS)
            assert response.status_code == 200 and response.json().get('is_mock', True) is not False, path
    # Explicit demo on a signed-in session never reads Postgres either.
    with patch('main._postgres_user', side_effect=AssertionError('postgres')), \
            patch('main._get_token', AsyncMock(return_value=None)):
        assert client.get('/api/strain', params={'demo': 'true'}, headers=HEADERS).json()['mode'] == 'demo'
