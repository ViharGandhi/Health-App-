"""Weekly Health Age snapshots on Postgres: inputs as stored by the sync, finalize-once gated on the sync cursors,
the endpoint, and a demo that never reads Postgres."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import health_age as ha
import health_age_weeks as weeks
import main
import user_profile
from sync.sync import set_state

TZ = 'Europe/Berlin'
ZONE = ZoneInfo(TZ)
MONDAY = datetime(2026, 12, 7, 9, 0, tzinfo=ZONE)
SUNDAY = date(2026, 12, 6)
FIRST = date(2026, 9, 1)


def new_user(pg, identity='health-1'):
    user = pg.execute('INSERT INTO users (google_health_user_id, time_zone) VALUES (%s, %s) RETURNING user_id',
                      (identity, TZ)).fetchone()[0]
    pg.execute("INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) "
               "VALUES (%s, '\\x00', 'k', now())", (user,))
    return user


def store_day(pg, user, day, *, steps=8000, rhr=60.0, asleep=450, azm=100 / 7, bed_hour=23):
    pg.execute('INSERT INTO daily_metrics (user_id, day, steps, google_rhr_bpm) VALUES (%s, %s, %s, %s)',
               (user, day, steps, rhr))
    start = datetime.combine(day - timedelta(days=1), datetime.min.time(), tzinfo=ZONE) + timedelta(hours=bed_hour)
    end = start + timedelta(minutes=asleep + 30)
    offset = int(end.utcoffset().total_seconds() // 60)
    pg.execute('INSERT INTO sleep_sessions (user_id, id, day, start_at, end_at, start_offset_min, end_offset_min, '
               'is_main, asleep_min) VALUES (%s, %s, %s, %s, %s, %s, %s, true, %s)',
               (user, f's{day}', day, start, end, offset, offset, asleep))
    if azm is not None:
        pg.execute("INSERT INTO daily_values (user_id, day, key, value) VALUES (%s, %s, 'azm', %s)",
                   (user, day.isoformat(), azm))


def store_history(pg, user, first=FIRST, last=date(2026, 12, 6), **kw):
    day = first
    while day <= last:
        store_day(pg, user, day, **kw)
        day += timedelta(days=1)


def mark_synced(pg, user, through=MONDAY, done=True):
    for key in weeks.REQUIRED_JOBS + ('active-zone-minutes',):
        set_state(pg, user, key, synced_through=int(through.timestamp()), backfill_days_done=180 if done else 90,
                  backfill_days_total=180)


def stored(pg, user):
    return dict(pg.execute('SELECT week, state FROM health_age_weeks WHERE user_id = %s', (user,)).fetchall())


def test_read_days_takes_the_stored_inputs_and_anchors_midpoints_at_noon(pg):
    user = new_user(pg)
    store_day(pg, user, date(2026, 12, 1), bed_hour=23, asleep=60)   # 23:00-00:30, midpoint 23:45
    store_day(pg, user, date(2026, 12, 2), bed_hour=24, asleep=0)    # 00:00-00:30, midpoint 00:15
    pg.execute("UPDATE daily_metrics SET light_moderate_min = 20, vigorous_peak_min = 5 WHERE user_id = %s", (user,))
    days = weeks.read_days(pg, user, date(2026, 11, 30), date(2026, 12, 3))
    assert sorted(days) == [date(2026, 12, 1), date(2026, 12, 2)]
    first, second = days[date(2026, 12, 1)], days[date(2026, 12, 2)]
    assert (first.steps, first.rhr, first.sleep_min, first.zone_min) == (8000, 60.0, 60, 10)  # 2 x vigorous+peak
    assert first.azm == pytest.approx(100 / 7)
    assert first.midpoint_min == pytest.approx(705) and second.midpoint_min == pytest.approx(735)
    assert not second.complete  # no minutes asleep


def test_snapshots_wait_for_the_sync_then_are_written_once(pg):
    user = new_user(pg)
    store_history(pg, user)
    # No cursors yet: computed on read, nothing stored.
    snapshots, latest, today, finalized = weeks.load(pg, user, MONDAY)
    assert latest == SUNDAY and today == date(2026, 12, 7) and len(snapshots) == 26 and not finalized
    assert snapshots[SUNDAY]['state'] == 'ready' and snapshots[SUNDAY]['delta_years'] == pytest.approx(0, abs=1e-9)
    assert stored(pg, user) == {}
    # Mid-backfill: still nothing.
    mark_synced(pg, user, done=False)
    weeks.load(pg, user, MONDAY)
    assert stored(pg, user) == {}
    # Backfill done and synced past every Sunday morning: all 26 are written, the early ones as building.
    mark_synced(pg, user)
    _, _, _, finalized = weeks.load(pg, user, MONDAY)
    rows = stored(pg, user)
    assert len(rows) == 26 and finalized == set(rows)
    assert rows[SUNDAY] == 'ready' and rows[ha.history_sundays(SUNDAY)[0]] == 'building'
    # Finalize-once: later changes to the inputs never touch a stored week.
    pg.execute('UPDATE daily_metrics SET google_rhr_bpm = 90 WHERE user_id = %s', (user,))
    snapshots, *_ = weeks.load(pg, user, MONDAY)
    assert snapshots[SUNDAY]['delta_years'] == pytest.approx(0, abs=1e-9)


def test_the_current_sunday_is_stored_only_once_synced_past_its_morning(pg):
    user = new_user(pg)
    store_history(pg, user)
    sunday_early = datetime(2026, 12, 6, 8, 0, tzinfo=ZONE)
    mark_synced(pg, user, through=sunday_early)
    snapshots, latest, _, finalized = weeks.load(pg, user, sunday_early)
    assert latest == SUNDAY and SUNDAY not in finalized and SUNDAY - timedelta(days=7) in finalized
    assert snapshots[SUNDAY]['state'] == 'ready'
    assert SUNDAY not in stored(pg, user)
    mark_synced(pg, user, through=MONDAY)
    weeks.load(pg, user, MONDAY)
    assert SUNDAY in stored(pg, user)


def test_users_are_kept_apart(pg):
    a, b = new_user(pg, 'health-a'), new_user(pg, 'health-b')
    store_history(pg, a)
    mark_synced(pg, a)
    mark_synced(pg, b)
    weeks.load(pg, a, MONDAY)
    snapshots, *_ = weeks.load(pg, b, MONDAY)
    assert snapshots[SUNDAY]['state'] == 'building' and snapshots[SUNDAY]['valid_weeks'] == 0
    assert stored(pg, a)[SUNDAY] == 'ready' and stored(pg, b)[SUNDAY] == 'building'


@pytest.fixture
def app_client(pg, monkeypatch):
    monkeypatch.setattr(main.pg_source, 'database_configured', lambda: True)
    monkeypatch.setattr(weeks, 'now', lambda: MONDAY)
    user = new_user(pg)
    with patch('main.get_session', return_value={'health_user_id': 'health-1'}), \
            patch('main._get_token', AsyncMock(return_value='token')), TestClient(main.app) as client:
        yield client, user


HEADERS = {'x-user-date': '2026-12-07', 'x-user-timezone': TZ}


def test_endpoint_building_state_reports_weeks_and_ready_date(pg, app_client):
    client, user = app_client
    store_history(pg, user, first=date(2026, 11, 12))
    body = client.get('/api/health-age', headers=HEADERS).json()
    assert body['is_mock'] is False and body['state'] == 'building' and body['health_age'] is None
    assert body['valid_weeks'] == 4 and body['ready_estimate'] == '2026-12-13'
    assert body['as_of'] == '2026-12-06' and body['next_update_in_days'] == 6
    assert body['needs_birth_date'] and len(body['history']) == 26
    assert body['pace']['state'] == 'building' and body['pace']['label'] == 'Ojas estimate'
    # The week switcher: an earlier loaded Sunday, its history ending there; the next update is unchanged.
    earlier = client.get('/api/health-age', params={'week': '2026-11-29'}, headers=HEADERS).json()
    assert earlier['as_of'] == '2026-11-29' and earlier['latest'] == '2026-12-06'
    assert earlier['valid_weeks'] == 3 and earlier['history'][-1]['date'] == '2026-11-29' and len(earlier['history']) == 25
    assert earlier['next_update'] == body['next_update']
    assert client.get('/api/health-age', params={'week': 'nope'}, headers=HEADERS).status_code == 422


def test_endpoint_value_with_birth_date(pg, app_client):
    client, user = app_client
    user_profile.save_profile(pg, user, '1990-06-01', birth_date='1990-06-01', timezone_name=TZ)
    store_history(pg, user, rhr=65)
    body = client.get('/api/health-age', headers=HEADERS).json()
    assert body['state'] == 'ready' and not body['needs_birth_date']
    assert body['delta_years'] == pytest.approx(0.272, abs=5e-4)  # spec case 2
    assert body['health_age'] == pytest.approx(body['chronological_age'] + 0.272, abs=5e-4)
    assert body['chronological_age'] == pytest.approx(ha.age_years(date(1990, 6, 1), SUNDAY))
    keys = [c['key'] for c in body['contributors']]
    assert keys == ['rhr', 'steps', 'sleep', 'azm', 'sleep_regularity', 'vo2']
    assert body['contributors'][-1]['included'] is False


def test_demo_never_reads_postgres():
    # No pg fixture: the autouse guard fails any Postgres access.
    with TestClient(main.app) as client:
        body = client.get('/api/health-age', params={'demo': 'true'}, headers={**HEADERS, 'x-user-age': '30'}).json()
        assert body['is_mock'] and body['state'] == 'ready' and body['chronological_age'] == pytest.approx(30.3, abs=.05)
        assert client.get('/api/health-age', headers=HEADERS).json()['is_mock']  # signed out: demo too
        week = client.get('/api/health-age', params={'demo': 'true', 'week': '2026-11-22'}, headers=HEADERS).json()
        assert week['as_of'] == '2026-11-22' and week['latest'] == '2026-12-06'
