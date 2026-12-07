"""Endpoints on Postgres: a signed-in account with a live Postgres grant reads ojas_test, never Google (outbound HTTP
is blocked by the test session); an account without one must reconnect; demo mode never reads Postgres."""
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import main
import strain_days
from sync.sync import set_state
from test_pg_source import DAYS, TZ, build_points, lm, store

HEADERS = {'x-user-date': DAYS[-1].isoformat(), 'x-user-timezone': TZ, 'x-user-age': '30', 'x-user-sex': 'm'}


@pytest.fixture
def app_client(pg, monkeypatch):
    monkeypatch.setattr(main.pg_source, 'database_configured', lambda: True)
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


def test_scored_endpoints_read_postgres_without_google(pg, app_client):
    client, user, points = app_client
    for path in ('/api/recovery', '/api/strain', '/api/sleep', '/api/dashboard', '/api/strain/analytics',
                 '/api/home/metrics', '/api/health', '/api/sleep/analytics', '/api/stress', '/api/training-load',
                 '/api/sleep/heart-rate', '/api/sleep/consistency/score', '/api/health/heart-rate'):
        response = client.get(path, headers=HEADERS)
        assert response.status_code == 200, (path, response.text)
        assert response.headers['Server-Timing'].startswith('api;dur='), path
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


def test_inputs_profile_and_awake_heart_rate_are_the_users_rows(pg, app_client):
    client, user, _ = app_client
    day = DAYS[-1].isoformat()
    assert client.put('/api/checkins', headers=HEADERS, json={'date': day, 'feeling': 4}).json() == {'date': day, 'feeling': 4}
    assert client.get('/api/checkins', headers=HEADERS).json() == {'checkins': [{'date': day, 'feeling': 4}]}
    saved = client.put('/api/effort', headers=HEADERS, json={'activity_id': 'run-1', 'date': day, 'rpe': 5, 'minutes': 30})
    assert saved.json() == {'activity_id': 'run-1', 'date': day, 'rpe': 5, 'minutes': 30.0, 'load': 150}
    assert client.get('/api/effort', headers=HEADERS).json()['daily_load'] == {day: 150}
    assert client.get('/api/training-load', headers=HEADERS).status_code == 200
    assert client.delete('/api/effort/run-1', headers=HEADERS).json() == {'deleted': True}
    assert pg.execute('SELECT count(*) FROM morning_checkins WHERE user_id = %s', (user,)).fetchone()[0] == 1
    profile = client.get('/api/profile', headers=HEADERS).json()
    assert profile == {'user_id': user, 'birth_date': None, 'age': None, 'sex': 'unknown', 'timezone': TZ,
                       'profile_version_id': None}
    profile = client.put('/api/profile', headers=HEADERS, json={'birth_date': '1990-01-01'}).json()
    assert profile['birth_date'] == '1990-01-01' and profile['age'] == 36 and profile['profile_version_id'] is not None
    # The saved age now drives Strain (over the header's 30).
    assert client.get('/api/strain', headers=HEADERS).json()['age_used'] == 36
    pg.execute("INSERT INTO awake_heart_rate (user_id, day, time_zone, payload) VALUES (%s, %s, %s, %s)",
               (user, DAYS[-2], TZ, '{"date": "x", "status": "ok", "value": 70}'))
    assert client.get('/api/health/awake-heart-rate', headers=HEADERS).json()['value'] == 70
    assert client.get('/api/health/awake-heart-rate', params={'day': DAYS[0].isoformat()},
                      headers=HEADERS).json()['status'] == 'not_calculated'


def test_a_session_without_a_live_grant_must_reconnect(pg, app_client):
    client, user, _ = app_client
    pg.execute('UPDATE oauth_tokens SET revoked_at = now() WHERE user_id = %s', (user,))
    for path in ('/api/recovery', '/api/strain', '/api/checkins', '/api/profile'):
        response = client.get(path, headers=HEADERS)
        assert response.status_code == 401 and 'Reconnect' in response.json()['detail'], path
    with patch('main.get_session', return_value={'access_token': 'x'}):
        response = client.get('/api/recovery', headers=HEADERS)
        assert response.status_code == 401 and 'identity missing' in response.json()['detail']


def test_an_unconfigured_database_is_a_clear_503(pg, app_client, monkeypatch):
    client, _, _ = app_client
    monkeypatch.setattr(main.pg_source, 'database_configured', lambda: False)
    response = client.get('/api/recovery', headers=HEADERS)
    assert response.status_code == 503 and 'not configured' in response.json()['detail']


def test_demo_mode_is_unchanged(pg, app_client):
    client, _, _ = app_client
    with patch('main.get_session', return_value=None), patch('main._get_token', AsyncMock(return_value=None)), \
            patch('main.pg_source.connection_provider', side_effect=AssertionError('postgres')):
        for path in ('/api/recovery', '/api/strain', '/api/dashboard'):
            response = client.get(path, headers=HEADERS)
            assert response.status_code == 200 and response.json().get('is_mock', True) is not False, path
    # Explicit demo on a signed-in session reads only the saved profile, never health data.
    with patch('main.PostgresHealthClient', side_effect=AssertionError('postgres')), \
            patch('main._get_token', AsyncMock(return_value=None)):
        assert client.get('/api/strain', params={'demo': 'true'}, headers=HEADERS).json()['mode'] == 'demo'
