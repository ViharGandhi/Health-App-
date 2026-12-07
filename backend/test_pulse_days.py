"""pulse_days on Postgres (ojas_test, via the pg fixture): finalize-once storage of the pulse features, the Sleep
Regularity Index, the wear streak, sleep need / debt, and the endpoints that show them."""
import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import history_testing as history
import main
import pulse_days
import pulse_scoring as ps
import strain_days
from pg_source import PostgresHealthClient
from sync.sync import set_state

TZ = ZoneInfo(history.TZ)
END = history.END
FIRST_HR = history.DAYS[-history.HR_DAYS]
NOW = history.lm(END) + 15 * 3600 + 600  # just after the last heart-rate sample
HEADERS = {'x-user-date': END.isoformat(), 'x-user-timezone': history.TZ, 'x-user-age': '30', 'x-user-sex': 'm'}


def _user(pg) -> int:
    user = pg.execute("INSERT INTO users (google_health_user_id, time_zone) VALUES ('health-1', %s) RETURNING user_id",
                      (history.TZ,)).fetchone()[0]
    history.build(pg, user)
    return user


def _synced(pg, user, through):
    for kind in ('heart-rate', 'exercise', 'steps', 'sleep'):
        set_state(pg, user, kind, synced_through=through)
    set_state(pg, user, 'sleep-rhr', last_success_at=through)


@pytest.fixture
def stored(pg):
    pulse_days._recent.clear()
    user = _user(pg)
    _synced(pg, user, NOW)
    yield pg, user
    pulse_days._recent.clear()


def _load(user, tz=TZ, through=END, now=NOW, persist=True, **kw):
    return asyncio.run(pulse_days.load(PostgresHealthClient(user, persist_strain=persist), tz, through, now, **kw))


def _count(pg, user, table='pulse_days'):
    return pg.execute(f'SELECT count(*) FROM {table} WHERE user_id = %s', (user,)).fetchone()[0]


def _reads(monkeypatch):
    calls = []
    real = pulse_days.read_inputs

    def counted(*args):
        calls.append(args)
        return real(*args)
    monkeypatch.setattr(pulse_days, 'read_inputs', counted)
    return calls


def test_ready_past_days_are_finalized_once_and_never_recomputed(stored, monkeypatch):
    pg, user = stored
    first = _load(user)
    assert min(first) == FIRST_HR and max(first) == END
    # Inputs reach 15:00 on END; a day is final 18 h after its end, so through END - 2.
    finalized = sorted(d for d, v in first.items() if v.finalized)
    assert finalized == [FIRST_HR + timedelta(days=i) for i in range((END - FIRST_HR).days - 1)]
    assert _count(pg, user) == _count(pg, user, 'pulse_day_minutes') == len(finalized)
    row = pg.execute('SELECT stress, params, sri, finalized_at FROM pulse_days WHERE user_id = %s AND day = %s',
                     (user, END - timedelta(days=2))).fetchone()
    assert row[1] == {'version': pulse_days.VERSION, 'time_zone': history.TZ, 'hr_source': 'raw'}
    assert row[0] == json.loads(json.dumps(first[END - timedelta(days=2)].stress))
    reads = _reads(monkeypatch)
    pulse_days._recent.clear()
    again = _load(user, minutes_for=[END - timedelta(days=3)])
    # Only the two live days are read and computed again, in one batch.
    assert len(reads) == 1
    for day in finalized:
        a, b = first[day], again[day]
        assert (a.hr_count, a.hr_minutes_am, a.hr_minutes_pm, a.sri) == (b.hr_count, b.hr_minutes_am, b.hr_minutes_pm, b.sri)
        assert json.loads(json.dumps(a.stress)) == b.stress
    stored_minutes = again[END - timedelta(days=3)]
    assert stored_minutes.stress_minutes == pytest.approx(first[END - timedelta(days=3)].stress_minutes, abs=1e-5)
    assert pg.execute('SELECT finalized_at FROM pulse_days WHERE user_id = %s AND day = %s',
                      (user, END - timedelta(days=2))).fetchone()[0] == row[3]
    # Live days come from the short-lived cache: nothing is read.
    _load(user)
    assert len(reads) == 1
    assert _count(pg, user) == len(finalized)


def test_nothing_is_stored_unsynced_in_another_zone_or_with_persistence_off(pg):
    pulse_days._recent.clear()
    user = _user(pg)
    _load(user)  # no sync cursors
    assert _count(pg, user) == 0
    _synced(pg, user, NOW)
    pulse_days._recent.clear()
    other = _load(user, tz=ZoneInfo('Europe/Berlin'))
    assert other and _count(pg, user) == 0
    pulse_days._recent.clear()
    _load(user, persist=False)
    assert _count(pg, user) == 0
    pulse_days._recent.clear()


def test_a_day_stays_live_after_an_unfinalized_day(stored):
    pg, user = stored
    hole = FIRST_HR + timedelta(days=4)
    # Unsynced beyond the hole: only the days before it may be stored.
    _synced(pg, user, pulse_days.bounds(hole, TZ)[1] + pulse_days.READY_LAG_S - 1)
    result = _load(user)
    assert sorted(d for d, v in result.items() if v.finalized) == [FIRST_HR + timedelta(days=i) for i in range(4)]
    pg.execute('DELETE FROM users WHERE user_id = %s', (user,))
    assert _count(pg, user) == _count(pg, user, 'pulse_day_minutes') == 0


def test_stress_rows_fold_only_earlier_days_and_score_still_minutes(stored):
    _, user = stored
    days = _load(user, minutes_for=[END])
    first, last = days[FIRST_HR], days[END]
    assert first.stress['baseline_days'] == 0 and first.stress['provisional']
    assert last.stress['baseline_days'] == (END - FIRST_HR).days and not last.stress['provisional']
    scored = [m for m in last.stress_minutes if m is not None]
    assert len(scored) == last.stress['low_min'] + last.stress['medium_min'] + last.stress['high_min'] > 0
    assert all(0 <= m <= 3 for m in scored)
    # Sleep, walking and the workout are never scored.
    start = pulse_days.bounds(END, TZ)[0]
    for minute in (3 * 60, 8 * 60 + 10, 13 * 60 + 10):
        assert last.minute_hr[minute] is not None and last.stress_minutes[minute] is None
    assert last.stress['latest']['ts'] < NOW and last.stress['latest']['ts'] >= start


def test_sri_uses_pulse_window_and_heart_rate_coverage(stored):
    pg, user = stored
    days = _load(user)
    sessions = pulse_days.read_sessions_by_day(pg, user, END - timedelta(days=14), END)
    minutes = {day: (d.hr_minutes_am, d.hr_minutes_pm) for day, d in days.items()}
    # The first heart-rate day has one covered period (its own morning), so no pair to compare.
    assert days[FIRST_HR].sri is None and sum(ps.sri_covered(minutes, FIRST_HR)) == 1
    for day, d in days.items():
        covered = ps.sri_covered(minutes, day)
        # Period k runs noon(day - 7 + k) to noon(day - 6 + k); the first needs FIRST_HR's morning at most.
        assert all(covered) == (day >= FIRST_HR + timedelta(days=6))
        start = pulse_days.bounds(day - timedelta(days=7), TZ)[0] + 12 * 3600
        expected = ps.sleep_regularity_index([s for k in range(-7, 1) for s in sessions.get(day + timedelta(days=k), [])],
                                             start, covered)
        assert d.sri == expected
        assert d.sri is None or -100 <= d.sri <= 100
    assert days[END].sri is not None
    assert asyncio.run(pulse_days.sri_by_day(PostgresHealthClient(user), TZ, END - timedelta(days=1), END, NOW)) == \
        {END - timedelta(days=1): days[END - timedelta(days=1)].sri, END: days[END].sri}


def test_wear_streak_counts_worn_days_and_today_only_after_six_hours(stored):
    _, user = stored
    client = PostgresHealthClient(user)
    assert asyncio.run(pulse_days.wear_streak(client, TZ, END, NOW)) == {'days': history.HR_DAYS, 'as_of': END.isoformat()}
    # The next day, with no heart rate yet, neither counts nor breaks the run.
    tomorrow = END + timedelta(days=1)
    later = pulse_days.bounds(tomorrow, TZ)[0] + 3600
    assert asyncio.run(pulse_days.wear_streak(client, TZ, tomorrow, later)) == {'days': history.HR_DAYS, 'as_of': END.isoformat()}
    # Two days on, yesterday has no heart rate: no streak.
    assert asyncio.run(pulse_days.wear_streak(client, TZ, END + timedelta(days=2), later + 86400)) is None


def test_sleep_need_and_debt_read_main_sleeps_and_naps(stored):
    pg, user = stored
    nights = pulse_days.read_sleep_nights(pg, user, END)
    mains = [n for n in nights if n.main_asleep_min is not None]
    assert len(mains) == 40 and {n.day for n in nights if n.nap_asleep_min} <= history.NAP_DAYS
    assert all(n.day not in history.MISSING_NIGHTS for n in mains)
    debt = asyncio.run(pulse_days.sleep_debt(PostgresHealthClient(user), END, 30))
    assert debt == ps.sleep_debt(nights, END, 30)
    prior = sorted(n.main_asleep_min / 60 for n in mains if n.day < END)[-28:]
    assert debt.need_hours == ps.personalized_need_hours([n.main_asleep_min / 60 for n in sorted(mains, key=lambda n: n.day)
                                                          if n.day < END][-28:], 30)
    assert prior and debt.debt_min >= 0
    result = pulse_days.need_result(debt)
    assert result.total_need_min == debt.need_hours * 60 and result.sleep_debt_min == debt.debt_min


def test_sleep_nights_are_staged_asleep_minutes_and_naps(stored):
    pg, user = stored
    nights = {n.day: n for n in pulse_days.read_sleep_nights(pg, user, END)}
    for i, day in enumerate(history.DAYS[-40:], start=30):
        if day in history.MISSING_NIGHTS:
            assert day not in nights or nights[day].main_asleep_min is None
            continue
        start, end = history.night(day, i)
        # Light + deep + REM: the night minus its 10-minute AWAKE segment.
        assert nights[day].main_asleep_min == pytest.approx((end - start) / 60 - 10)
        assert nights[day].nap_asleep_min == (35 if day in history.NAP_DAYS else 0)


def test_sleep_debt_accumulates_after_short_nights(stored):
    pg, user = stored
    day = END - timedelta(days=8)  # after the 388- and 408-minute nights
    nights = pulse_days.read_sleep_nights(pg, user, day)
    debt = asyncio.run(pulse_days.sleep_debt(PostgresHealthClient(user), day, 30))
    # The ledger by hand: credited = main + the previous day's naps, carry 0.55, zero under 10 minutes.
    by_day = {n.day: n for n in nights}
    owed = 0.0
    for d in sorted(d for d, n in by_day.items() if n.main_asleep_min is not None)[-14:]:
        nap = by_day[d - timedelta(days=1)].nap_asleep_min if d - timedelta(days=1) in by_day else 0
        owed = .55 * max(debt.need_hours * 60 + owed - (by_day[d].main_asleep_min + nap), 0)
        owed = 0 if owed < 10 else owed
    assert debt.debt_min > 30 and debt.debt_min == pytest.approx(owed, abs=.05)


@pytest.fixture
def history_client(pg, monkeypatch):
    monkeypatch.setattr(main.pg_source, 'database_configured', lambda: True)
    monkeypatch.setattr(main, '_real_today', lambda tz: END)
    strain_days._recent.clear()
    pulse_days._recent.clear()
    user = _user(pg)
    pg.execute("INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) "
               "VALUES (%s, '\\x00', 'k', now())", (user,))
    with patch('main.get_session', return_value={'health_user_id': 'health-1'}), \
            patch('main._get_token', AsyncMock(return_value='token')), TestClient(main.app) as client:
        yield client, user
    pulse_days._recent.clear()


@pytest.mark.timeout(120)
def test_endpoints_show_pulse_need_consistency_streaks_and_stress(pg, history_client):
    client, user = history_client
    get = lambda path, headers=HEADERS, **params: client.get(path, params=params, headers=headers).json()
    debt = asyncio.run(pulse_days.sleep_debt(PostgresHealthClient(user), END, 30))
    sleep = get('/api/sleep')
    assert sleep['sleep_need']['total_need_min'] == debt.need_hours * 60
    assert sleep['tonight_sleep_need']['total_need_min'] == debt.tonight_need_hours * 60
    assert sleep['sleep_need']['sleep_debt_min'] == sleep['tonight_sleep_need']['sleep_debt_min'] == debt.debt_min
    assert sleep['sleep_need_hours'] == debt.need_hours
    short = END - timedelta(days=8)
    owed = asyncio.run(pulse_days.sleep_debt(PostgresHealthClient(user), short, 30)).debt_min
    sleep = get('/api/sleep', headers={**HEADERS, 'x-user-date': short.isoformat()})
    assert owed > 0 and sleep['sleep_need']['sleep_debt_min'] == owed and sleep['sleep_debt_hours'] == owed / 60
    days = _load(user, now=None)
    analytics = get('/api/sleep/analytics', timeframe='W')
    night = next(n for n in analytics['days'] if n['date'] == END.isoformat())
    assert night['consistency'] == ps.sri_display(days[END].sri) is not None
    score = get('/api/sleep/consistency/score', timeframe='W')
    assert score['latest_score'] == round(ps.sri_display(days[END].sri), 1)
    home = get('/api/home/metrics')
    assert home['wear_streak'] == {'days': history.HR_DAYS, 'as_of': END.isoformat()}
    past = get('/api/home/metrics', headers={**HEADERS, 'x-user-date': (END - timedelta(days=1)).isoformat()})
    assert past['wear_streak'] is None
    steps = get('/api/strain/analytics', metric='steps', timeframe='W')
    daily = asyncio.run(PostgresHealthClient(user).get_daily_steps(END - timedelta(days=729), END))
    assert steps['steps_goal'] == ps.steps_goal(daily, END, True)
    assert 'steps_goal' not in get('/api/strain/analytics', timeframe='W')
    stress = get('/api/stress')
    current = stress['current']
    assert stress['model'] == 'pulse-daytime-hr-v1' and not stress['is_mock'] and len(stress['days']) == 7
    assert current['date'] == END.isoformat() and current['status'] == 'estimated' and current['points']
    assert current['minutes'] == {'low': days[END].stress['low_min'], 'medium': days[END].stress['medium_min'],
                                  'high': days[END].stress['high_min']}
    assert all(d['points'] == [] for d in stress['days'][:-1])
    assert {o['kind'] for o in current['overlays']} == {'sleep', 'activity'}
