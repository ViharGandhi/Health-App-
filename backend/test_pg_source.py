"""pg_source: Google-shaped fixtures -> sync.map + upsert into ojas_test -> PostgresHealthClient must return what
GoogleHealthClient's parsers return for the same fixtures (no network; per-test rollback)."""
import asyncio
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
import re

import pytest

from google_health_client import GoogleHealthClient
from health_read_store import clock, point_clock
from sleep_rhr import METHOD
from sync.client import TimeWindow
from sync.map import map_heart_rate
from sync.sync import Job, Writer, set_state, write_sleep_rhr
from sync.time import local_midnight
from sync_testing import TZ, daily_point, exercise_point, hr_point, hrv_point, iso, level_point, rollup_point, sleep_point

import pg_source
from pg_source import PostgresHealthClient

OFFSET = 19800
DAYS = [date(2026, 9, 21) + timedelta(days=i) for i in range(7)]


def lm(day):
    return local_midnight(day.isoformat() if isinstance(day, date) else day, TZ)


# --- A fixture "Google": filters fixture points as the API filters them ---------------------------------

_TWO = re.compile(r'([a-z0-9_.]+) >= "([^"]+)" AND \1 < "([^"]+)"')
_ONE = re.compile(r'([a-z0-9_.]+) < "([^"]+)"')


def google_filter(point, expression):
    m = _TWO.fullmatch(expression)
    field, lower, upper = (m.group(1), clock(m.group(2)), clock(m.group(3))) if m else (
        _ONE.fullmatch(expression).group(1), None, clock(_ONE.fullmatch(expression).group(2)))
    if field == 'heart_rate.sample_time.civil_time':
        t = point['heartRate']['sampleTime']
        instant = datetime.fromisoformat(t['physicalTime'].replace('Z', '+00:00'))
        stamp = clock((instant.replace(tzinfo=None) + timedelta(seconds=float(t['utcOffset'][:-1]))).isoformat())
    else:
        stamp = point_clock(point, field)
    return stamp is not None and (lower is None or lower <= stamp) and stamp < upper


class FixtureClient(GoogleHealthClient):
    """GoogleHealthClient answering from in-memory fixtures (the shapes Google returns)."""

    def __init__(self, points, steps):
        super().__init__('fixture')
        self.points, self.steps = points, steps

    async def _points(self, data_type, filter_expr, *, reconcile=True):
        if data_type == 'daily-resting-heart-rate':
            return []  # never Google's: see test_resting_hr_comes_only_from_sleep_rhr
        return [p for p in self.points.get(data_type, []) if google_filter(p, filter_expr)]

    async def get_daily_steps(self, start, end):
        return {d: v for d, v in self.steps.items() if start <= d <= end}


# --- Fixtures ----------------------------------------------------------------------------------------------

def build_points():
    points = {k: [] for k in ('sleep', 'exercise', 'heart-rate', 'heart-rate-variability', 'activity-level',
                              'daily-heart-rate-variability', 'daily-respiratory-rate',
                              'daily-sleep-temperature-derivations', 'daily-oxygen-saturation', 'daily-vo2-max')}
    for i, day in enumerate(DAYS):
        start, end = lm(day) - 3600 - 600 * i, lm(day) + 6 * 3600 + 900 * i
        third = (end - start) // 4
        stages = [('LIGHT', start, start + third), ('DEEP', start + third, start + 2 * third),
                  ('AWAKE', start + 2 * third, start + 2 * third + 300), ('REM', start + 2 * third + 300, end)]
        points['sleep'].append(sleep_point(f'users/1/dataTypes/sleep/dataPoints/n{i}', start, end,
                                           main=True if i % 2 else None, stages=stages))
        for k in range(0, end - start, 300):
            points['heart-rate-variability'].append(hrv_point(start + k, 30 + (i * 7 + k // 300) % 25))
        ds = day.isoformat()
        points['daily-heart-rate-variability'].append(daily_point(
            'dailyHeartRateVariability', ds, averageHeartRateVariabilityMilliseconds=30.5 + i,
            deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds=40 + i))
        points['daily-respiratory-rate'].append(daily_point('dailyRespiratoryRate', ds, breathsPerMinute=14.2 + i / 10))
        points['daily-sleep-temperature-derivations'].append(daily_point(
            'dailySleepTemperatureDerivations', ds, nightlyTemperatureCelsius=33.1 + i / 10,
            baselineTemperatureCelsius=33.0, relativeNightlyStddev30dCelsius=0.2))
        if i != 3:
            points['daily-oxygen-saturation'].append(daily_point('dailyOxygenSaturation', ds, averagePercentage=96 + i % 2))
        if i % 3 == 0:
            points['daily-vo2-max'].append(daily_point('dailyVo2Max', ds, vo2Max=44.5))
    # A nap, and a day with two unflagged non-nap sleeps (our main_sleep_key decides).
    nap_day = DAYS[3]
    points['sleep'].append(sleep_point('users/1/dataTypes/sleep/dataPoints/nap', lm(nap_day) + 14 * 3600,
                                       lm(nap_day) + 14 * 3600 + 2400, nap=True, asleep=35))
    points['sleep'].append(sleep_point('users/1/dataTypes/sleep/dataPoints/extra', lm(DAYS[4]) + 8 * 3600,
                                       lm(DAYS[4]) + 8 * 3600 + 3000))
    points['sleep'].sort(key=lambda p: p['sleep']['interval']['startTime'])
    points['exercise'] = [
        exercise_point('users/1/dataTypes/exercise/dataPoints/run', lm(DAYS[2]) + 18 * 3600, lm(DAYS[2]) + 19 * 3600),
        exercise_point('users/1/dataTypes/exercise/dataPoints/late', lm(DAYS[4]) + 23 * 3600 + 1800,
                       lm(DAYS[5]) + 1800, kind='WALKING'),
    ]
    # Heart rate every 30 s over four days; the last day was recorded at a different offset (travel).
    t0 = lm(DAYS[1]) - 7200
    for k, ts in enumerate(range(t0, lm(DAYS[5]), 30)):
        points['heart-rate'].append(hr_point(ts, 55 + (k * 7) % 60, offset_s=7200 if ts >= lm(DAYS[4]) else OFFSET))
    for k, ts in enumerate(range(lm(DAYS[1]), lm(DAYS[2]), 900)):
        points['activity-level'].append(level_point(ts, ts + 900, ('SEDENTARY', 'LIGHTLY_ACTIVE', 'VERY_ACTIVE')[k % 3]))
    steps = {day: 4000 + 321 * i for i, day in enumerate(DAYS) if i != 2}
    return points, steps


def store(pg, user, points, steps):
    w = Writer(TZ, user)
    win = TimeWindow(lm(DAYS[0]) - 86400 * 2, lm(DAYS[-1]) + 86400 * 2)
    for type_id in ('daily-heart-rate-variability', 'daily-respiratory-rate', 'daily-sleep-temperature-derivations',
                    'daily-oxygen-saturation', 'daily-vo2-max'):
        w.write(pg, Job(type_id, 'daily', type_id), points[type_id], win)
    w.write(pg, Job('sleep', 'sleep', 'sleep'), points['sleep'], win)
    w.write(pg, Job('exercise', 'exercise', 'exercise'), points['exercise'], win)
    w.write(pg, Job('steps-daily', 'rollup', 'steps'),
            [rollup_point('steps', d.isoformat(), countSum=str(n)) for d, n in steps.items()], win)
    w.write_hr(pg, map_heart_rate(points['heart-rate'], TZ), win)
    w.write_hrv(pg, [(DAYS[0].isoformat(), win.start, win.end, points['heart-rate-variability'])])
    w.write_activity_levels(pg, points['activity-level'], win)


@pytest.fixture
def user(pg):
    user = pg.execute("INSERT INTO users (google_health_user_id, time_zone) VALUES ('health-1', %s) RETURNING user_id",
                      (TZ,)).fetchone()[0]
    pg.execute("INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) "
               "VALUES (%s, '\\x00', 'k', now())", (user,))
    return user


@pytest.fixture
def source(pg, user, monkeypatch):
    monkeypatch.setattr(pg_source, 'connection_provider', lambda: nullcontext(pg))
    points, steps = build_points()
    store(pg, user, points, steps)
    return PostgresHealthClient(user), FixtureClient(points, steps)


def run(coroutine):
    return asyncio.run(coroutine)


# --- Shape parity ---------------------------------------------------------------------------------------

def test_daily_history_matches_google_shapes(source):
    pg, google = source
    start, end = DAYS[0] - timedelta(days=3), DAYS[-1]
    metrics = ('hrv', 'deep_sleep_hrv', 'spo2', 'respiratory_rate', 'skin_temperature', 'vo2_max')
    expected = run(google.get_health_history(start, end, metrics))
    assert run(pg.get_health_history(start, end, metrics)) == expected
    assert len(expected['hrv']) == 7 and len(expected['spo2']) == 6 and len(expected['vo2_max']) == 3
    for day in DAYS:
        assert run(pg.get_daily_hrv(day)) == run(google.get_daily_hrv(day))
        assert run(pg.get_deep_sleep_hrv(day)) == run(google.get_deep_sleep_hrv(day))
    assert run(pg.get_hrv_history(3)) == []  # date.today() is far past the fixtures in both
    assert run(pg.get_daily_steps(DAYS[0], DAYS[-1])) == run(google.get_daily_steps(DAYS[0], DAYS[-1]))


def test_intraday_heart_rate_matches_including_own_offsets(source):
    pg, google = source
    for first, last in ((DAYS[1], None), (DAYS[1], DAYS[4]), (DAYS[4], DAYS[5]), (DAYS[0], DAYS[0])):
        for preserve in (False, True):
            expected = run(google.get_intraday_heart_rate(first, last, preserve_offset=preserve))
            assert run(pg.get_intraday_heart_rate(first, last, preserve_offset=preserve)) == expected
            # The fast path equals the inherited parser over rebuilt points.
            assert run(GoogleHealthClient.get_intraday_heart_rate(pg, first, last, preserve_offset=preserve)) == expected
    assert len(run(pg.get_intraday_heart_rate(DAYS[2]))) == 2880
    sleep = run(google.get_sleep_stage_points(DAYS[2], DAYS[2]))[0]['sleep']['interval']
    a, b = (datetime.fromisoformat(sleep[k].replace('Z', '+00:00')) for k in ('startTime', 'endTime'))
    assert run(pg.get_sleep_heart_rate_points(a, b)) == run(google.get_sleep_heart_rate_points(a, b))


def test_sleep_and_workout_readers_match(source):
    pg, google = source
    start, end = DAYS[0], DAYS[-1]
    assert run(pg.get_sleep_stage_points(start, end)) == run(google.get_sleep_stage_points(start, end))
    assert run(pg.get_sleep_stage_points(None, DAYS[3])) == run(google.get_sleep_stage_points(None, DAYS[3]))
    assert run(pg._sleep_records(start, end)) == run(google._sleep_records(start, end))
    assert len(run(pg._sleep_records(start, end))) == 7
    for method in ('get_sleep_need_history', 'get_nap_minutes_history', 'get_sleep_trend_history',
                   'get_main_sleep_timing_history'):
        assert run(getattr(pg, method)(start, end)) == run(getattr(google, method)(start, end)), method
    assert run(pg.get_nap_minutes_history(start, end)) == {DAYS[3]: 35.0}
    for day in DAYS:
        assert run(pg.get_sleep_session(day)) == run(google.get_sleep_session(day))
    assert run(pg.get_sleep_history_nights(7, DAYS[-1])) == run(google.get_sleep_history_nights(7, DAYS[-1]))
    for preserve in (False, True):
        assert (run(pg.get_workout_sessions(start, end, preserve_offset=preserve))
                == run(google.get_workout_sessions(start, end, preserve_offset=preserve)))
    assert len(run(pg.get_workout_sessions(DAYS[4], DAYS[4]))) == 1


def test_samples_levels_and_stress_points_match(source):
    pg, google = source
    assert run(pg.get_activity_level_points(DAYS[1], DAYS[1])) == run(google.get_activity_level_points(DAYS[1], DAYS[1]))
    assert len(run(pg.get_activity_level_points(DAYS[1], DAYS[1]))) == 96
    assert run(pg.get_sleep_stress_points(DAYS[2], DAYS[4])) == run(google.get_sleep_stress_points(DAYS[2], DAYS[4]))
    start = datetime.combine(DAYS[1], datetime.min.time(), tzinfo=timezone.utc)
    field = 'heart_rate_variability.sample_time.physical_time'
    expression = f'{field} >= "{start.isoformat()}" AND {field} < "{(start + timedelta(days=3)).isoformat()}"'
    assert (run(pg._points('heart-rate-variability', expression))
            == run(google._points('heart-rate-variability', expression)))
    # "Fresh" reads come from storage as well; Google is never called (the session blocks HTTP anyway).
    assert run(pg._fetch_points('exercise', f'exercise.interval.civil_start_time >= "{DAYS[2]}" AND '
                                f'exercise.interval.civil_start_time < "{DAYS[3]}"')) == [build_points()[0]['exercise'][0]]
    with pytest.raises(RuntimeError):
        run(pg.get_health_user_id())


def test_resting_hr_comes_only_from_sleep_rhr(pg, source, user):
    client, _ = source
    # Google's own daily resting HR is stored for display; it must never reach scoring.
    Writer(TZ, user).write(pg, Job('daily-resting-heart-rate', 'daily', 'daily-resting-heart-rate'),
                           [daily_point('dailyRestingHeartRate', d.isoformat(), beatsPerMinute=70) for d in DAYS],
                           TimeWindow(lm(DAYS[0]), lm(DAYS[-1])))
    assert run(client.get_health_history(DAYS[0], DAYS[-1], ('rhr',))) == {'rhr': []}
    set_state(pg, user, 'heart-rate', synced_through=lm(DAYS[-1]) + 86400)
    written = write_sleep_rhr(pg, user, lambda: (lm(DAYS[-1]) + 86400) * 1000)
    assert len(written) == 7
    pg.execute("INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) "
               "VALUES (%s, '2026-09-19', 'x', 'OTHER', '{\"value\": 40}', now())", (user,))
    rows = dict(pg.execute('SELECT day, payload FROM sleep_rhr WHERE user_id = %s AND method = %s',
                           (user, METHOD)).fetchall())
    history = run(client.get_health_history(DAYS[0] - timedelta(days=5), DAYS[-1], ('rhr',)))['rhr']
    assert history == [{'date': d.isoformat(), 'value': float(rows[d]['value']), 'estimated': None, 'method': METHOD}
                       for d in sorted(rows) if rows[d]['value'] is not None]
    assert run(client.get_resting_heart_rate(DAYS[2])) == float(rows[DAYS[2]]['value'])


def test_non_rem_hr_and_vo2_estimate_are_served_when_stored(pg, source, user):
    client, _ = source
    pg.execute('UPDATE daily_metrics SET non_rem_hr = 52, vo2max_estimated = true WHERE user_id = %s AND day = %s',
               (user, DAYS[0]))
    history = run(client.get_health_history(DAYS[0], DAYS[0], ('nrem_hr', 'vo2_max')))
    assert history == {'nrem_hr': [{'date': DAYS[0].isoformat(), 'value': 52.0, 'estimated': None, 'method': None}],
                       'vo2_max': [{'date': DAYS[0].isoformat(), 'value': 44.5, 'estimated': True, 'method': None}]}


def test_night_hrv_windows_counts_the_main_sleep_ending_on_the_day(pg, source, user):
    client, google = source
    for i, day in enumerate(DAYS):
        night = next(p for p in google.points['sleep'] if p['name'].endswith(f'/n{i}'))['sleep']['interval']
        a, b = (datetime.fromisoformat(night[k].replace('Z', '+00:00')).timestamp() for k in ('startTime', 'endTime'))
        expected = len([p for p in google.points['heart-rate-variability']
                        if a <= datetime.fromisoformat(p['heartRateVariability']['sampleTime']['physicalTime']
                                                       .replace('Z', '+00:00')).timestamp() <= b])
        assert run(client.night_hrv_windows(day)) == expected
    assert run(client.night_hrv_windows(DAYS[0] - timedelta(days=1))) is None


def test_filters_parse_both_google_forms():
    assert pg_source.parse_filter('sleep.interval.civil_end_time < "2026-09-24"') == (
        'sleep.interval.civil_end_time', None, '2026-09-24T00:00:00.000000')
    assert pg_source.parse_filter('heart_rate.sample_time.physical_time >= "2026-09-24T00:00:00+05:30" AND '
                                  'heart_rate.sample_time.physical_time < "2026-09-24T01:00:00Z"') == (
        'heart_rate.sample_time.physical_time', '2026-09-23T18:30:00.000000', '2026-09-24T01:00:00.000000')
    assert pg_source.parse_filter('x.date >= "2026-09-24" AND x.date < "2026-09-24"') is None
    with pytest.raises(ValueError):
        pg_source.read_points(None, 1, 'daily-heart-rate-zones', 'x.date >= "2026-09-24" AND x.date < "2026-09-25"')
