"""One-time Fitbit baseline seed: the conversion inverts the app's typical range, the seed shapes Recovery's early
reference and stops mattering once Recovery's window is full of own nights, and it is saved once."""
import math
import random
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import baseline_seed as bs
import history_testing as history
import main
import strain_days
from recovery_analytics import typical_ranges
from recovery_score import baseline_bounds, recovery_from_history, robust
from sleep_rhr import METHOD

DAY = date(2026, 12, 7)


def own_history(first: date, last: date, seed=1, hrv=45.0, rhr=55.0, resp=15.0):
    rng = random.Random(seed)
    out = {'hrv': [], 'rhr': [], 'respiratory_rate': [], 'skin_temperature': []}
    day = first
    while day <= last:
        key = day.isoformat()
        out['hrv'].append({'date': key, 'value': hrv * math.exp(rng.gauss(0, .12))})
        out['rhr'].append({'date': key, 'value': rhr + rng.gauss(0, 1.5), 'method': METHOD})
        out['respiratory_rate'].append({'date': key, 'value': resp + rng.gauss(0, .3)})
        day += timedelta(days=1)
    return out


def test_conversion_inverts_the_typical_range():
    hist = own_history(DAY - timedelta(days=90), DAY)
    ranges = typical_ranges(hist, DAY)
    start, end = baseline_bounds(DAY)
    window = [p for p in hist['hrv'] if start.isoformat() <= p['date'] <= end.isoformat()]
    center, spread = robust([math.log(p['value']) for p in window], .05)
    assert bs.reference('hrv', ranges['hrv']['low'], ranges['hrv']['high']) == pytest.approx((center, spread))
    rhr = [p['value'] for p in hist['rhr'] if start.isoformat() <= p['date'] <= end.isoformat()]
    assert bs.reference('rhr', ranges['rhr']['low'], ranges['rhr']['high']) == pytest.approx(robust(rhr, 1.0))
    assert bs.reference('respiratory_rate', 14, 16) == (15, 1)


@pytest.mark.parametrize('n', [2, 3, 17, 42, 60])
def test_pseudo_nights_alone_reproduce_the_seed_reference(n):
    values = bs.pseudo_values(3.8, 0.2, n)
    assert len(values) == n and robust(values, 0.0) == pytest.approx((3.8, 0.2))
    assert bs.pseudo_values(3.8, 0.2, 1) == [3.8] and bs.pseudo_values(3.8, 0.2, 0) == []


def test_validation():
    assert bs.validate({'hrv': (30, 60), 'rhr': None}) == {'hrv': (30.0, 60.0)}
    for bad in ({}, {'hrv': None}, {'hrv': (60, 30)}, {'hrv': (40, 40)}, {'rhr': (20, 60)},
                {'respiratory_rate': (10, 45)}, {'skin_temperature': (-1, 1)}):
        with pytest.raises(ValueError):
            bs.validate(bad)


def seed_for(hist, rhr_offset=0.0, **ranges):
    first = {m: date.fromisoformat(hist[m][0]['date']) if hist.get(m) else None for m in bs.METRICS}
    return bs.BaselineSeed(ranges, first, rhr_offset=rhr_offset)


def test_seed_fills_only_window_days_before_the_first_own_night():
    first = DAY - timedelta(days=30)           # own nights from 1 to 30 days ago
    hist = own_history(first, DAY)
    seed = seed_for(hist, hrv=(30.0, 60.0))
    start, end = baseline_bounds(DAY)
    assert seed.pseudo_days('hrv', DAY) == [start + timedelta(days=i) for i in range((first - start).days)]
    augmented = seed.augment(hist, DAY)
    assert len(augmented['hrv']) == len(hist['hrv']) + (first - start).days
    assert augmented['rhr'] is hist['rhr'] and hist['hrv'][0]['date'] == first.isoformat()  # input unchanged
    # A later gap in own data is never filled.
    gappy = {**hist, 'hrv': [p for p in hist['hrv'] if p['date'] != (first + timedelta(days=5)).isoformat()]}
    assert len(seed.augment(gappy, DAY)['hrv']) == len(gappy['hrv']) + (first - start).days


def test_seed_shapes_the_early_reference_and_ends_building():
    hist = own_history(DAY - timedelta(days=20), DAY, hrv=45)     # 13 own baseline nights: still building
    plain = recovery_from_history(hist, DAY, age=30)
    assert plain.status == 'building_reference' and plain.baseline_days == 13
    high = recovery_from_history(hist, DAY, age=30, seed=seed_for(hist, hrv=(60.0, 90.0), rhr=(45.0, 50.0)))
    low = recovery_from_history(hist, DAY, age=30, seed=seed_for(hist, hrv=(25.0, 40.0), rhr=(58.0, 64.0)))
    assert high.status == low.status == 'ok'
    # Own HRV of ~45 ms reads low against a 60-90 ms seed and high against 25-40 ms.
    assert high.percent < 50 < low.percent and high.components['z_rhr'] < 0 < low.components['z_rhr']
    # Counts and confidence describe the user's own nights only.
    assert high.baseline_days == 13 and high.rhr_baseline_days == 13 and high.confidence == 'low'


def test_seed_blends_with_own_nights_then_stops_mattering():
    first = DAY - timedelta(days=50)
    hist = own_history(first, DAY + timedelta(days=30), hrv=45)
    seed = seed_for(hist, hrv=(60.0, 90.0), rhr=(45.0, 50.0), respiratory_rate=(14.0, 16.0))
    results = []
    for offset in (0, 10, 17):
        day = DAY + timedelta(days=offset)
        own = recovery_from_history(hist, day, age=30)
        seeded = recovery_from_history(hist, day, age=30, seed=seed)
        results.append((len(seed.pseudo_days('hrv', day)), own, seeded))
    (n0, own0, seeded0), (n1, own1, seeded1), (n2, own2, seeded2) = results
    assert n0 > n1 > 0 == n2
    assert seeded0.components['z_hrv_raw'] < seeded1.components['z_hrv_raw'] < own1.components['z_hrv_raw']
    # The window now starts on the first own night: the seed has no effect at all.
    assert baseline_bounds(DAY + timedelta(days=17))[0] == first
    assert seeded2 == own2


def test_rhr_pseudo_nights_need_a_comparable_reading_today():
    hist = own_history(DAY - timedelta(days=20), DAY)
    hist['rhr'] = [p for p in hist['rhr'] if p['date'] != DAY.isoformat()]
    augmented = seed_for(hist, rhr=(45.0, 50.0)).augment(hist, DAY)
    assert augmented['rhr'] is hist['rhr']


def test_rhr_seed_moves_onto_our_sleep_rhr_and_waits_for_paired_days():
    hist = own_history(DAY - timedelta(days=20), DAY)
    assert seed_for(hist, rhr_offset=None, rhr=(74.0, 80.0)).augment(hist, DAY)['rhr'] is hist['rhr']
    seed = seed_for(hist, rhr_offset=-5.3, rhr=(74.0, 80.0))
    assert seed.reference('rhr') == pytest.approx((71.7, 3.0))
    pseudo = [p['value'] for p in seed.augment(hist, DAY)['rhr'] if p.get('seed')]
    assert pseudo and all(p_method == METHOD for p_method in
                          (p['method'] for p in seed.augment(hist, DAY)['rhr'] if p.get('seed')))
    assert robust(pseudo, 0.0) == pytest.approx((71.7, 3.0))


# --- Storage and endpoints ---------------------------------------------------------------------------

def new_user(pg):
    return pg.execute("INSERT INTO users (google_health_user_id) VALUES ('seed-1') RETURNING user_id").fetchone()[0]


def test_save_once_then_locked(pg):
    user = new_user(pg)
    assert bs.load(pg, user) is None
    bs.save(pg, user, {'hrv': (30, 60), 'rhr': (50, 58)})
    seed = bs.load(pg, user)
    assert seed.ranges == {'hrv': (30, 60), 'rhr': (50, 58)} and seed.entered_at is not None
    with pytest.raises(bs.SeedLocked):
        bs.save(pg, user, {'respiratory_rate': (14, 16)})
    assert set(bs.load(pg, user).ranges) == {'hrv', 'rhr'}


def test_rhr_offset_is_the_median_gap_over_paired_days(pg):
    user = new_user(pg)
    for i in range(8):
        day = DAY - timedelta(days=i)
        pg.execute('INSERT INTO daily_metrics (user_id, day, google_rhr_bpm) VALUES (%s, %s, %s)', (user, day, 70 + i))
        if i < 5 or i == 7:
            pg.execute("INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) "
                       "VALUES (%s, %s, 's', %s, %s::jsonb, now())", (user, day, METHOD, f'{{"value": {65 + i}}}'))
    assert bs.rhr_offset(pg, user) == (None, 6)   # one short of MIN_RHR_PAIRS
    pg.execute("INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) "
               "VALUES (%s, %s, 's', %s, '{\"value\": 72}', now())", (user, DAY - timedelta(days=6), METHOD))
    assert bs.rhr_offset(pg, user) == (pytest.approx(-5.0), 7)
    bs.save(pg, user, {'rhr': (70, 76)})
    assert bs.load(pg, user).reference('rhr') == pytest.approx((68.0, 3.0))


def test_first_days_and_own_nights_follow_recoverys_inputs(pg):
    user = new_user(pg)
    for i in range(10):
        day = DAY - timedelta(days=20 + i)
        pg.execute('INSERT INTO daily_metrics (user_id, day, hrv_ms, resp_bpm) VALUES (%s, %s, %s, %s)',
                   (user, day, 40, None if i % 2 else 15))
        pg.execute("INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) "
                   "VALUES (%s, %s, 's', %s, '{}', now())", (user, day, METHOD if i < 5 else 'OTHER'))
    assert bs.first_days(pg, user) == {'hrv': DAY - timedelta(days=29), 'rhr': DAY - timedelta(days=24),
                                       'respiratory_rate': DAY - timedelta(days=28)}
    assert bs.own_nights(pg, user, DAY) == {'hrv': 10, 'rhr': 5, 'respiratory_rate': 5}


@pytest.fixture
def history_client(pg, monkeypatch):
    monkeypatch.setattr(main.pg_source, 'database_configured', lambda: True)
    strain_days._recent.clear()
    user = pg.execute("INSERT INTO users (google_health_user_id, time_zone) VALUES ('health-1', %s) RETURNING user_id",
                      (history.TZ,)).fetchone()[0]
    pg.execute("INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) "
               "VALUES (%s, '\\x00', 'k', now())", (user,))
    history.build(pg, user)
    with patch('main.get_session', return_value={'health_user_id': 'health-1'}), \
            patch('main._get_token', AsyncMock(return_value='token')), TestClient(main.app) as client:
        yield client, user


@pytest.mark.timeout(120)
def test_endpoints_save_once_and_recovery_uses_the_seed_only_early(pg, history_client):
    client, user = history_client
    early = history.DAYS[25]   # Recovery's window for this day lies mostly before the fixture's first night
    headers = lambda day: {'x-user-date': day.isoformat(), 'x-user-timezone': history.TZ, 'x-user-age': '30'}
    before_early = client.get('/api/recovery', headers=headers(early)).json()
    before_end = client.get('/api/recovery', headers=headers(history.END)).json()
    analytics_before = client.get('/api/recovery/analytics', params={'end_date': early.isoformat()},
                                  headers=headers(history.END)).json()
    empty = client.get('/api/baseline-seed', headers=headers(history.END)).json()
    assert empty['saved'] is False and empty['metrics']['hrv']['low'] is None

    body = {'hrv': {'low': 60, 'high': 90}, 'rhr': {'low': 45, 'high': 50}, 'respiratory_rate': {'low': 13, 'high': 15}}
    saved = client.put('/api/baseline-seed', json=body, headers=headers(history.END))
    assert saved.status_code == 200, saved.text
    info = saved.json()
    assert info['locked'] and info['entered_at'] and info['metrics']['hrv']['low'] == 60
    assert info['metrics']['hrv']['reference']['center'] == pytest.approx(math.sqrt(60 * 90))
    # The fixture has no Fitbit daily resting HR, so the resting-HR seed waits (no method offset yet).
    assert info['metrics']['rhr']['reference'] is None and info['metrics']['rhr']['method_pairs'] == 0
    # On the fixture's last day Recovery's window is already full of own nights.
    assert info['metrics']['rhr']['pseudo_nights'] == 0 and info['metrics']['hrv']['pseudo_nights'] == 0
    assert client.put('/api/baseline-seed', json={'hrv': {'low': 20, 'high': 30}},
                      headers=headers(history.END)).status_code == 409
    assert client.get('/api/baseline-seed', headers=headers(history.END)).json()['metrics']['hrv']['high'] == 90

    after_early = client.get('/api/recovery', headers=headers(early)).json()
    after_end = client.get('/api/recovery', headers=headers(history.END)).json()
    assert after_early['score'] != before_early['score'] and 'Fitbit app' in after_early['status_reason']
    assert after_early['baseline_days'] == before_early['baseline_days']
    # On the fixture's last day the 60-day window is full of own nights: identical to no seed.
    assert after_end == before_end
    analytics_after = client.get('/api/recovery/analytics', params={'end_date': early.isoformat()},
                                 headers=headers(history.END)).json()
    assert [d['recovery'] for d in analytics_after['days']] != [d['recovery'] for d in analytics_before['days']]
    assert analytics_after['typical_ranges'] == analytics_before['typical_ranges']  # display ranges stay own-data


def test_bad_seed_is_rejected(pg, history_client):
    client, _ = history_client
    headers = {'x-user-date': history.END.isoformat(), 'x-user-timezone': history.TZ}
    assert client.put('/api/baseline-seed', json={'hrv': {'low': 90, 'high': 60}}, headers=headers).status_code == 400
    assert client.put('/api/baseline-seed', json={}, headers=headers).status_code == 400
    assert client.get('/api/baseline-seed', headers=headers).json()['saved'] is False
