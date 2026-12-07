"""Phase 6 endpoints (routers/): demo output that never reads Postgres, and the connected paths on a fresh account
(cold start) and with answers saved."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import main
import user_profile

TZ = 'Europe/Berlin'
HEADERS = {'x-user-timezone': TZ}


def test_demo_endpoints_never_read_postgres():
    # No pg fixture: the autouse guard fails any Postgres access.
    with TestClient(main.app) as client:
        plan = client.get('/api/sleep/planner', params={'demo': 'true'}, headers=HEADERS).json()
        assert plan['is_mock'] and plan['state'] == 'ready' and [p['share'] for p in plan['plans']] == [1, 0.85, 0.7]
        assert plan['plans'][0]['bedtime_min'] < plan['plans'][1]['bedtime_min'] < plan['plans'][2]['bedtime_min']
        fc = client.get('/api/recovery/forecast', params={'demo': 'true'}, headers=HEADERS).json()
        assert fc['is_mock'] and fc['state'] == 'ready' and 0 <= fc['low'] <= fc['charge'] <= fc['high'] <= 100
        eb = client.get('/api/energy-bank', params={'demo': 'true'}, headers=HEADERS).json()
        assert eb['is_mock'] and eb['state'] == 'ready' and len(eb['curve']) in (1380, 1440, 1500)
        assert 5 <= eb['value'] <= 100 and eb['top_drains'][0]['label'] == 'Running'
        fit = client.get('/api/fitness', params={'demo': 'true'}, headers={**HEADERS, 'x-user-age': '35'}).json()
        assert fit['is_mock'] and fit['state'] == 'ready' and fit['estimate'] and 0 <= fit['percentile'] <= 100
        archive = client.get('/api/reports', headers=HEADERS).json()  # signed out: demo
        assert archive['is_mock'] and archive['weeks'] and archive['months']
        week = archive['weeks'][0]['period']
        report = client.get(f'/api/reports/{week}', params={'demo': 'true'}, headers=HEADERS).json()
        assert report['is_mock'] and report['period'] == week and report['next'] is None
        assert client.get('/api/reports/2026-W99x', params={'demo': 'true'}).status_code == 400
        assert client.get('/api/reports/2001-W01', params={'demo': 'true'}).status_code == 404
        journal = client.get('/api/journal', params={'demo': 'true'}, headers=HEADERS).json()
        assert journal['is_mock'] and len(journal['behaviours']) == 9 and journal['teaser']['ready']
        insights = client.get('/api/journal/insights', params={'demo': 'true'}, headers=HEADERS).json()
        assert insights['is_mock'] and insights['items'][0]['key'] == 'alcohol' and insights['items'][0]['delta'] < 0
        # Saving needs an account.
        assert client.put('/api/journal', json={'day': '2026-12-01', 'tag': 'alcohol', 'value': True}).status_code == 401
        assert client.put('/api/profile/body', json={'sex': 'male', 'weight_kg': 80}).status_code == 401
        assert client.put('/api/push/subscription', json={'endpoint': 'https://fcm.googleapis.com/x',
                                                           'keys': {'p256dh': 'a', 'auth': 'b'}}).status_code == 401


def test_push_public_key_is_generated_once(tmp_path):
    with TestClient(main.app) as client:
        first = client.get('/api/push/public-key').json()['public_key']
        assert client.get('/api/push/public-key').json()['public_key'] == first
    assert (tmp_path / '.env').read_text().count('VAPID_PUBLIC_KEY=') == 1


@pytest.fixture
def connected(pg, monkeypatch):
    monkeypatch.setattr(main.pg_source, 'database_configured', lambda: True)
    user = pg.execute('INSERT INTO users (google_health_user_id, time_zone) VALUES (%s, %s) RETURNING user_id',
                      ('p6-health', TZ)).fetchone()[0]
    pg.execute("INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) "
               "VALUES (%s, '\\x00', 'k', now())", (user,))
    with patch('main.get_session', return_value={'health_user_id': 'p6-health'}), \
            patch('main._get_token', AsyncMock(return_value='token')), TestClient(main.app) as client:
        yield client, user


def test_cold_start_states(pg, connected):
    client, _ = connected
    plan = client.get('/api/sleep/planner', headers=HEADERS).json()
    assert plan['is_mock'] is False and plan['state'] == 'calibrating' and plan['nights_left'] == 7
    fc = client.get('/api/recovery/forecast', headers=HEADERS).json()
    assert fc['state'] == 'building' and fc['scored_days'] == 0 and fc['required_days'] == 14
    eb = client.get('/api/energy-bank', headers=HEADERS).json()
    assert eb['state'] == 'unavailable'
    assert client.get('/api/fitness', headers=HEADERS).json()['state'] == 'no_data'
    assert client.get('/api/reports', headers=HEADERS).json() == {'is_mock': False, 'weeks': [], 'months': []}
    insights = client.get('/api/journal/insights', headers=HEADERS).json()
    assert insights['items'] == [] and insights['is_mock'] is False


def test_journal_round_trip(pg, connected):
    client, user = connected
    today = datetime.now(timezone.utc).astimezone(__import__('zoneinfo').ZoneInfo(TZ)).date()
    day = (today - timedelta(days=1)).isoformat()
    saved = client.put('/api/journal', json={'day': day, 'tag': 'alcohol', 'value': True}, headers=HEADERS).json()
    assert saved['entries'] == {'alcohol': True} and saved['done']
    view = client.get('/api/journal', params={'day': day}, headers=HEADERS).json()
    assert view['entries'] == {'alcohol': True} and view['history'][0]['yes'] == ['Alcohol']
    assert client.put('/api/journal', json={'day': day, 'tag': 'nope', 'value': True}, headers=HEADERS).status_code == 400
    future = (today + timedelta(days=1)).isoformat()
    assert client.put('/api/journal', json={'day': future, 'tag': 'alcohol', 'value': True},
                      headers=HEADERS).status_code == 400
    client.put('/api/journal', json={'day': day, 'tag': 'alcohol', 'value': None}, headers=HEADERS)
    assert client.get('/api/journal', params={'day': day}, headers=HEADERS).json()['done'] is False


def test_body_profile_and_fitness(pg, connected):
    client, user = connected
    user_profile.save_profile(pg, user, '1985-03-01', birth_date='1985-03-01', timezone_name=TZ)
    pg.execute('INSERT INTO daily_metrics (user_id, day, vo2max_daily) VALUES (%s, %s, 44.0)',
               (user, date.today() - timedelta(days=2)))
    assert client.get('/api/fitness', headers=HEADERS).json()['state'] == 'needs_profile'
    assert client.put('/api/profile/body', json={'sex': 'other'}, headers=HEADERS).status_code == 422
    assert client.put('/api/profile/body', json={'sex': 'male', 'weight_kg': 10}, headers=HEADERS).status_code == 400
    assert client.put('/api/profile/body', json={'sex': 'male', 'weight_kg': 80}, headers=HEADERS).json() == \
        {'sex': 'male', 'weight_kg': 80.0}
    fit = client.get('/api/fitness', headers=HEADERS).json()
    assert fit['state'] == 'ready' and fit['sex'] == 'male' and fit['source'] == 'daily' and fit['estimate']
    assert fit['category'] == 'excellent'  # 44 at 41, male: about the 72nd percentile
    # Strain's sex is untouched: the profile still says unknown, so Strain keeps its default male coefficients.
    assert client.get('/api/profile', headers=HEADERS).json()['sex'] == 'unknown'
    with patch('main._client_day', return_value=date.today()):
        from starlette.requests import Request
        request = Request({'type': 'http', 'method': 'GET', 'path': '/', 'headers': [(b'x-user-timezone', TZ.encode())],
                           'query_string': b''})
        strain_client = main._health_client('token', request)
    assert strain_client.strain_sex == 'm' and strain_client.strain_sex_defaulted is True


def test_push_subscription_validation(pg, connected):
    import web_push
    from cryptography.hazmat.primitives.asymmetric import ec
    client, user = connected
    p256dh = web_push.b64u(web_push._public_bytes(ec.generate_private_key(ec.SECP256R1())))
    auth = web_push.b64u(b'0123456789abcdef')
    good = {'endpoint': 'https://fcm.googleapis.com/fcm/send/xyz', 'keys': {'p256dh': p256dh, 'auth': auth}}
    assert client.put('/api/push/subscription', json={**good, 'endpoint': 'https://internal.example/x'},
                       headers=HEADERS).status_code == 400
    assert client.put('/api/push/subscription', json={**good, 'keys': {'p256dh': 'AAAA', 'auth': auth}},
                       headers=HEADERS).status_code == 400
    assert client.put('/api/push/subscription', json=good, headers=HEADERS).json() == {'subscribed': True}
    assert [s[0] for s in web_push.subscriptions(pg, user)] == [good['endpoint']]
    assert client.request('DELETE', '/api/push/subscription', json={'endpoint': good['endpoint']},
                          headers=HEADERS).json() == {'subscribed': False}
    assert web_push.subscriptions(pg, user) == []
