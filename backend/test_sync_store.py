"""backend/sync storage and jobs against the Postgres test database (per-test rollback), with a fake Google API.

Covers upsert-if-changed and dirty marking, session prune, HR replace-merge, compaction's skip rule, the HRV and
activity-level jobs, sleep_rhr write-once, token storage, and full pulls (backfill, re-import, failures, resume).
"""
from datetime import date, timedelta

import pytest

from sync import samples
from sync.client import TimeWindow
from sync.oauth import (Google, GoogleError, TokenResult, get_access_token, missing_scopes, save_grant,
                        save_login_grant, SCOPES)
from sync.samples import compact_hr, merge_samples
from sync.sync import JOBS, BACKFILL_DAYS, GoogleSource, Job, Writer, upsert, write_sleep_rhr
from sync.time import bucket_date, local_midnight
from sync_testing import NOW_MS, T, TZ, Clock, FakeGoogle, daily_point, exercise_point, hr_point, hrv_point, \
    json_response, level_point, rollup_point, sleep_point

GOOGLE = Google('cid', 'csecret')


def lm(day):
    return local_midnight(day, TZ)


@pytest.fixture
def key(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv('HEALTH_CREDENTIAL_KEY', Fernet.generate_key().decode())


@pytest.fixture
def user(pg, key):
    return save_login_grant(pg, 'health-1', {'access_token': 'at-1', 'refresh_token': 'rt-1', 'expires_in': 3600},
                            email='me@example.test', now=lambda: NOW_MS)


def dirty(pg, user):
    return [d.isoformat() for (d,) in pg.execute('SELECT day FROM intraday_dirty WHERE user_id = %s ORDER BY day', (user,))]


def clear_dirty(pg, user):
    pg.execute('DELETE FROM intraday_dirty WHERE user_id = %s', (user,))


def count(pg, table, user):
    return pg.execute(f'SELECT count(*) FROM {table} WHERE user_id = %s', (user,)).fetchone()[0]


# --- Upserts and dirty marking -------------------------------------------------------------------------

def test_upsert_writes_only_changed_rows_and_returns_them(pg, user):
    rows = [{'day': '2026-09-10', 'hrv_ms': 40, 'source': 'google'}, {'day': '2026-09-11', 'hrv_ms': 41.5, 'source': 'google'}]
    assert {r['day'] for r in upsert(pg, 'daily_metrics', ['day'], user, rows)} == {'2026-09-10', '2026-09-11'}
    assert upsert(pg, 'daily_metrics', ['day'], user, rows) == []
    rows[1]['hrv_ms'] = 42
    assert upsert(pg, 'daily_metrics', ['day'], user, rows) == [{'day': '2026-09-11'}]
    # Same key twice: the last wins. Columns a row lacks keep their default.
    assert upsert(pg, 'daily_metrics', ['day'], user, [{'day': '2026-09-12', 'resp_bpm': 14},
                                                     {'day': '2026-09-12', 'resp_bpm': 15}]) == [{'day': '2026-09-12'}]
    assert pg.execute("SELECT resp_bpm, hrv_ms FROM daily_metrics WHERE user_id = %s AND day = '2026-09-12'",
                      (user,)).fetchone() == (15, None)


def test_upsert_chunks_large_inputs(pg, user):
    rows = [{'ts': lm('2026-09-10') + 300 * i, 'rmssd_ms': 30 + i % 7, 'utc_offset_min': 330} for i in range(2500)]
    assert len(upsert(pg, 'hrv_samples', ['ts'], user, rows)) == 2500
    assert upsert(pg, 'hrv_samples', ['ts'], user, rows) == []


def test_a_daily_job_marks_only_changed_days_dirty_and_never_rewrites_a_sealed_day(pg, user):
    w = Writer(TZ, user)
    job = Job('daily-respiratory-rate', 'daily', 'daily-respiratory-rate')
    points = [daily_point('dailyRespiratoryRate', d, breathsPerMinute=v) for d, v in (('2026-09-10', 14), ('2026-09-11', 15))]
    win = TimeWindow(lm('2026-09-10'), lm('2026-09-12'))
    assert w.write(pg, job, points, win) is True
    assert dirty(pg, user) == ['2026-09-10', '2026-09-11']
    clear_dirty(pg, user)
    assert w.write(pg, job, points, win) is False and dirty(pg, user) == []
    pg.execute("UPDATE daily_metrics SET sealed_at = now() WHERE user_id = %s AND day = '2026-09-10'", (user,))
    points[0]['dailyRespiratoryRate']['breathsPerMinute'] = 20
    assert w.write(pg, job, points, win) is False
    assert pg.execute("SELECT resp_bpm FROM daily_metrics WHERE user_id = %s AND day = '2026-09-10'", (user,)).fetchone()[0] == 14


# --- Sessions: segments and prune ------------------------------------------------------------------

def night(name, day, *, hours=7, main=None, processed=True):
    end = lm(day) + 7 * 3600
    start = end - hours * 3600
    stages = ([('LIGHT', start, start + 3600), ('DEEP', start + 3600, start + 7200), ('REM', start + 7200, end)]
              if hours > 2 else [('LIGHT', start, end)])
    return sleep_point(name, start, end, main=main, processed=processed, stages=stages)


def test_sleep_writes_sessions_and_segments_then_prunes_what_google_dropped(pg, user):
    w = Writer(TZ, user)
    job = Job('sleep', 'sleep', 'sleep')
    win = TimeWindow(lm('2026-09-01'), lm('2026-09-20'))
    points = [night('s/1', '2026-09-10'), night('s/2', '2026-09-11')]
    assert w.write(pg, job, points, win) is True
    assert count(pg, 'sleep_sessions', user) == 2 and count(pg, 'sleep_segments', user) == 6
    row = pg.execute("SELECT is_main, end_offset_min, type, period_min, raw->>'name' FROM sleep_sessions "
                     "WHERE user_id = %s AND id = 's/1'", (user,)).fetchone()
    assert row == (True, 330, 'STAGES', 420, 's/1')
    clear_dirty(pg, user)
    assert w.write(pg, job, points, win) is False and dirty(pg, user) == []
    # A stage edit re-segments that night only.
    points[1]['sleep']['stages'][1]['type'] = 'REM'
    assert w.write(pg, job, points, win) is True and dirty(pg, user) == ['2026-09-11']
    clear_dirty(pg, user)
    # A point we cannot read blocks the prune; then a clean answer without s/1 deletes it and its segments.
    assert w.write(pg, job, [points[1], {'sleep': {'interval': {}}}], win) is False
    assert count(pg, 'sleep_sessions', user) == 2
    w.write(pg, job, [points[1]], win)
    assert [r[0] for r in pg.execute('SELECT id FROM sleep_sessions WHERE user_id = %s', (user,))] == ['s/2']
    assert count(pg, 'sleep_segments', user) == 3 and dirty(pg, user) == ['2026-09-10']
    # Rows outside the re-listed window are never touched.
    w.write(pg, job, [night('s/9', '2026-09-25')], TimeWindow(lm('2026-09-20'), lm('2026-09-30')))
    w.write(pg, job, [], TimeWindow(lm('2026-09-01'), lm('2026-09-05')))
    assert count(pg, 'sleep_sessions', user) == 2


def test_exercises_prune_and_a_zero_length_workout_is_skipped_without_blocking_it(pg, user):
    w = Writer(TZ, user)
    job = Job('exercise', 'exercise', 'exercise')
    win = TimeWindow(lm('2026-09-01'), lm('2026-09-20'))
    a, b = lm('2026-09-10') + 6 * 3600, lm('2026-09-11') + 6 * 3600
    w.write(pg, job, [exercise_point('e/1', a, a + 1800), exercise_point('e/2', b, b + 1800)], win)
    assert pg.execute("SELECT active_duration_s, start_offset_min, exercise_type, distance_m FROM exercises "
                      "WHERE id = 'e/1'").fetchone() == (1740, 330, 'RUNNING', 5000)
    clear_dirty(pg, user)
    w.write(pg, job, [exercise_point('e/2', b, b + 1800), exercise_point('e/0', a, a)], win)
    assert [r[0] for r in pg.execute('SELECT id FROM exercises WHERE user_id = %s', (user,))] == ['e/2']
    assert dirty(pg, user) == ['2026-09-10']


# --- Heart rate and steps samples ------------------------------------------------------------------

def test_hr_replace_merge_inside_the_window_keeps_samples_outside_and_an_empty_window_never_wipes(pg, user):
    w = Writer(TZ, user)
    d = lm('2026-09-10')
    first = {d + 10: (60, 330), d + 20: (61, 330), d + 7200: (70, 330)}
    assert w.write_hr(pg, first, TimeWindow(d, d + 86400)) is True
    assert dirty(pg, user) == ['2026-09-10']
    clear_dirty(pg, user)
    # Re-fetch of the first hour: d+20 was deleted upstream, d+10 changed; d+7200 is outside the window.
    assert w.write_hr(pg, {d + 10: (62, 330)}, TimeWindow(d, d + 3600)) is True
    assert [(s['ts'] - d, s['bpm']) for s in samples.read_hr(pg, user, d, d + 86400)] == [(10, 62), (7200, 70)]
    assert w.write_hr(pg, {}, TimeWindow(d, d + 86400)) is False
    assert len(samples.read_hr(pg, user, d, d + 86400)) == 2
    assert w.write_hr(pg, {d + 10: (62, 330)}, TimeWindow(d, d + 3600)) is False
    # Buckets are UTC days and offsets travel with each sample.
    assert samples.read_hr(pg, user, d, d + 11)[0]['utc_offset_min'] == 330
    assert w.last_sample(pg, 'hr') == d + 7200


def test_steps_keep_the_larger_count_per_minute(pg, user):
    d = lm('2026-09-10')
    merge_samples(pg, 'steps', user, d, d + 600, {d: 10, d + 60: 5}, 'max')
    changed = merge_samples(pg, 'steps', user, d, d + 600, {d: 8, d + 60: 9}, 'max')
    assert changed == [d + 60]
    assert samples.read_samples(pg, 'steps', user, d, d + 600) == [(d, 10), (d + 60, 9)]


def test_compaction_waits_for_finalized_strain_on_every_local_day_the_utc_day_touches(pg, user):
    b = samples.bucket_of(lm('2026-08-01'))  # a UTC day, touching local Aug 1 and Aug 2 in Kolkata
    base = b * 86400
    merge_samples(pg, 'hr', user, base, base + 86400,
                  {base + 0: (60, 330), base + 30: (63, 330), base + 59: (64, 330), base + 61: (80, 330)}, 'replace')
    first_local = date(2026, 8, 1)
    assert bucket_date(b) == date(2026, 7, 31)
    assert compact_hr(pg, user, b + 1, TZ) == 0  # no strain rows: not finalized
    pg.execute("INSERT INTO strain_days (user_id, day, result, params, finalized) VALUES (%s, %s, '{}', '{}', true)",
               (user, first_local - timedelta(days=1)))
    pg.execute("INSERT INTO strain_days (user_id, day, result, params, finalized) VALUES (%s, %s, '{}', '{}', false)",
               (user, first_local))
    assert compact_hr(pg, user, b + 1, TZ) == 0  # the second local day is not finalized yet
    pg.execute('UPDATE strain_days SET finalized = true, finalized_at = now() WHERE user_id = %s', (user,))
    assert compact_hr(pg, user, b, TZ) == 0  # the cutoff is exclusive
    assert compact_hr(pg, user, b + 1, TZ) == 1
    row = pg.execute('SELECT offsets, "values", utc_offset_min, minute FROM hr_days WHERE user_id = %s', (user,)).fetchone()
    assert row == ([0, 60], [62, 80], [330, 330], True)  # mean 62.33 -> 62
    assert compact_hr(pg, user, b + 1, TZ) == 0


# --- Ojas jobs: HRV and activity levels -------------------------------------------------------------

def source(fake, clock):
    return GoogleSource(GOOGLE, TZ, http=fake.client(), sleep=clock.sleep, now=clock.now)


def test_hrv_is_fetched_per_main_sleep_window_and_replaced_within_it(pg, user):
    fake, clock = FakeGoogle(), Clock()
    w = Writer(TZ, user)
    w.write(pg, Job('sleep', 'sleep', 'sleep'), [night('s/1', '2026-09-10', main=True), night('nap', '2026-09-10', hours=1, main=False)],
            TimeWindow(lm('2026-09-01'), lm('2026-09-20')))
    start, end = lm('2026-09-10'), lm('2026-09-10') + 7 * 3600
    fake.points['heart-rate-variability'] = [hrv_point(start + 300 * i, 30 + i) for i in range(5)] + [hrv_point(end + 600, 99)]
    client = source(fake, clock)._client(pg, user)
    win = TimeWindow(lm('2026-09-01'), lm('2026-09-20'))
    assert w.write_hrv(pg, w.fetch_hrv(pg, client, win)) is True
    assert count(pg, 'hrv_samples', user) == 5  # only the main sleep's window, never the nap or after waking
    assert all('heart_rate_variability.sample_time.physical_time >= "2026-09-' in f for f in fake.filters('heart-rate-variability'))
    clear_dirty(pg, user)
    assert w.write_hrv(pg, w.fetch_hrv(pg, client, win)) is False
    fake.points['heart-rate-variability'] = fake.points['heart-rate-variability'][1:]
    assert w.write_hrv(pg, w.fetch_hrv(pg, client, win)) is True and dirty(pg, user) == ['2026-09-10']
    assert count(pg, 'hrv_samples', user) == 4
    fake.points['heart-rate-variability'] = []
    assert w.write_hrv(pg, w.fetch_hrv(pg, client, win)) is False and count(pg, 'hrv_samples', user) == 4


def test_activity_levels_upsert_and_prune_within_the_window(pg, user):
    w = Writer(TZ, user)
    job = Job('activity-level', 'activity_level', 'activity-level', 14)
    d = lm('2026-09-10')
    win = TimeWindow(d, d + 86400)
    assert w.write(pg, job, [level_point(d, d + 60), level_point(d + 60, d + 120, 'LIGHTLY_ACTIVE')], win) is True
    clear_dirty(pg, user)
    assert w.write(pg, job, [level_point(d, d + 60), level_point(d + 60, d + 120, 'LIGHTLY_ACTIVE')], win) is False
    assert w.write(pg, job, [level_point(d + 60, d + 120, 'VERY_ACTIVE')], win) is True
    assert [tuple(r) for r in pg.execute('SELECT level, utc_offset_min FROM activity_level_intervals WHERE user_id = %s',
                                         (user,))] == [('very_active', 330)]
    # An unreadable point blocks the prune; a whole window Google now answers empty is cleared, like sessions.
    assert w.write(pg, job, [{'activityLevel': {}}], win) is False and count(pg, 'activity_level_intervals', user) == 1
    assert w.write(pg, job, [], win) is True and count(pg, 'activity_level_intervals', user) == 0


# --- Sleep resting HR (write-once) ------------------------------------------------------------------

def test_sleep_rhr_is_written_once_after_heart_rate_covers_the_main_sleep(pg, user):
    w = Writer(TZ, user)
    w.write(pg, Job('sleep', 'sleep', 'sleep'), [night('s/1', '2026-09-10', main=True),
                                                 night('s/2', '2026-09-11', main=True, processed=False)],
            TimeWindow(lm('2026-09-01'), lm('2026-09-20')))
    start, end = lm('2026-09-10'), lm('2026-09-10') + 7 * 3600
    w.write_hr(pg, {start + 30 * i: (50 + i % 3, 330) for i in range(7 * 120)}, TimeWindow(start, end))
    assert write_sleep_rhr(pg, user) == []  # the heart-rate cursor has not reached the night's end
    from sync.sync import set_state
    set_state(pg, user, 'heart-rate', synced_through=lm('2026-09-12'))
    assert write_sleep_rhr(pg, user, lambda: NOW_MS) == ['2026-09-10']  # s/2 is not processed yet
    sleep_id, method, payload = pg.execute('SELECT sleep_id, method, payload FROM sleep_rhr WHERE user_id = %s',
                                           (user,)).fetchone()
    assert (sleep_id, method, payload['status']) == ('s/1', 'ASLEEP_TIME_WEIGHTED_V1', 'ok')
    assert 50 <= payload['value'] <= 52 and payload['sample_count'] > 0
    # Later heart-rate changes never rewrite it.
    w.write_hr(pg, {start + 30 * i: (90, 330) for i in range(7 * 120)}, TimeWindow(start, end))
    assert write_sleep_rhr(pg, user) == []
    assert pg.execute('SELECT payload FROM sleep_rhr WHERE user_id = %s', (user,)).fetchone()[0] == payload


# --- Token storage ---------------------------------------------------------------------------------

def test_tokens_are_stored_encrypted_and_refreshed_like_pulse(pg, user):
    access, refresh, key_id, scopes = pg.execute(
        'SELECT access_token_enc, refresh_token_enc, key_id, scopes FROM oauth_tokens WHERE user_id = %s', (user,)).fetchone()
    assert b'at-1' not in bytes(access) and b'rt-1' not in bytes(refresh) and len(key_id) == 16
    assert scopes == SCOPES and missing_scopes(pg, user) == []
    assert pg.execute('SELECT email, time_zone FROM users WHERE user_id = %s', (user,)).fetchone()[0] == 'me@example.test'
    fake, clock = FakeGoogle(), Clock()
    assert get_access_token(pg, user, GOOGLE, http=fake.client(), now=clock.now) == 'at-1' and fake.calls == []
    # Within a minute of expiry: refreshed, the unrotated refresh token kept.
    clock.t += (3600 - 30) * 1000
    assert get_access_token(pg, user, GOOGLE, http=fake.client(), now=clock.now) == 'at-2'
    assert get_access_token(pg, user, GOOGLE, http=fake.client(), now=clock.now) == 'at-2'
    assert len(fake.calls) == 1 and b'refresh_token=rt-1' in fake.calls[0].content
    fake.token = lambda r: json_response({'access_token': 'at-3', 'expires_in': 3600, 'refresh_token': 'rt-2',
                                          'scope': SCOPES[0]})
    assert get_access_token(pg, user, GOOGLE, http=fake.client(), now=clock.now, force=True) == 'at-3'
    assert missing_scopes(pg, user) == SCOPES[1:]
    get_access_token(pg, user, GOOGLE, http=fake.client(), now=clock.now, force=True)
    assert b'refresh_token=rt-2' in fake.calls[-1].content
    # A 503 is not a revocation; invalid_grant is.
    fake.token = lambda r: json_response({'error': 'temporarily_unavailable'}, 503)
    with pytest.raises(GoogleError, match='temporarily_unavailable'):
        get_access_token(pg, user, GOOGLE, http=fake.client(), now=clock.now, force=True)
    fake.token = lambda r: json_response({'error': 'invalid_grant', 'error_description': 'rt-2 is bad'}, 400)
    with pytest.raises(GoogleError) as err:
        get_access_token(pg, user, GOOGLE, http=fake.client(), now=clock.now, force=True)
    assert str(err.value) == '[google] token refresh: auth_revoked (HTTP 400)'
    with pytest.raises(GoogleError, match='auth_revoked'):
        get_access_token(pg, user, GOOGLE, http=fake.client(), now=clock.now)


def test_a_grant_without_a_refresh_token_only_updates_a_working_grant(pg, user, monkeypatch):
    other = pg.execute("INSERT INTO users (google_health_user_id) VALUES ('health-2') RETURNING user_id").fetchone()[0]
    with pytest.raises(GoogleError, match='auth_revoked'):
        save_grant(pg, other, TokenResult(ok=True, status=200, access_token='x', expires_in=3600), now=lambda: NOW_MS)
    assert count(pg, 'oauth_tokens', other) == 0
    save_grant(pg, user, TokenResult(ok=True, status=200, access_token='at-9', expires_in=3600), now=lambda: NOW_MS)
    assert get_access_token(pg, user, GOOGLE, now=lambda: NOW_MS) == 'at-9'
    # Another key cannot read the tokens, and says so with a code only.
    from cryptography.fernet import Fernet
    monkeypatch.setenv('HEALTH_CREDENTIAL_KEY', Fernet.generate_key().decode())
    with pytest.raises(GoogleError, match='token_key_mismatch'):
        get_access_token(pg, user, GOOGLE, now=lambda: NOW_MS)
    with pytest.raises(GoogleError, match='not_connected'):
        get_access_token(pg, other, GOOGLE, now=lambda: NOW_MS)


def test_the_sign_in_grant_upserts_the_user_and_stores_a_reconnect(pg, key):
    first = save_login_grant(pg, 'health-7', {'access_token': 'a', 'refresh_token': 'r', 'expires_in': 3600})
    pg.execute('UPDATE oauth_tokens SET revoked_at = now() WHERE user_id = %s', (first,))
    again = save_login_grant(pg, 'health-7', {'access_token': 'b', 'refresh_token': 'r2', 'expires_in': 3600,
                                              'scope': ' '.join(SCOPES)})
    assert again == first
    assert pg.execute('SELECT revoked_at FROM oauth_tokens WHERE user_id = %s', (first,)).fetchone()[0] is None
    with pytest.raises(GoogleError, match='bad_token_response'):
        save_login_grant(pg, 'health-7', {'access_token': 'b'})


# --- Full pulls ------------------------------------------------------------------------------------

def seeded_fake():
    fake = FakeGoogle()
    fake.points['daily-respiratory-rate'] = [daily_point('dailyRespiratoryRate', '2026-09-30', breathsPerMinute=14),
                                             daily_point('dailyRespiratoryRate', '2026-04-10', breathsPerMinute=13)]
    fake.points['sleep'] = [night('s/1', '2026-10-01', main=True)]
    fake.points['exercise'] = [exercise_point('e/1', lm('2026-09-30') + 6 * 3600, lm('2026-09-30') + 7 * 3600)]
    start = lm('2026-10-01')
    fake.points['heart-rate'] = [hr_point(start + 60 * i, 55 + i % 4) for i in range(7 * 60)] + [hr_point(T - 600, 80)]
    fake.points['heart-rate-variability'] = [hrv_point(start + 300 * i, 40) for i in range(12)]
    fake.points['activity-level'] = [level_point(T - 7200, T - 3600)]
    fake.rollups['steps'] = [rollup_point('steps', '2026-10-01', countSum='9000')]
    return fake


def test_first_pull_backfills_180_days_oldest_first_then_reimport_changes_nothing(pg, user):
    fake, clock = seeded_fake(), Clock()
    src = source(fake, clock)
    assert src.pull(pg, user) == {'changed': True}
    states = {r[0]: r[1:] for r in pg.execute(
        'SELECT data_type, backfill_days_done, backfill_days_total, last_error, extract(epoch FROM synced_through)::bigint '
        'FROM sync_state WHERE user_id = %s', (user,))}
    assert states['sleep'][:3] == (180, 180, None) and T <= states['sleep'][3] < T + 60  # now, after the throttle's waits
    assert states['activity-level'][:2] == (14, 14)
    assert all(err is None for err in (v[2] for v in states.values())), states
    # Oldest first: the first sleep window starts 179 days before today's local midnight.
    assert fake.filters('sleep')[0].startswith(f'sleep.interval.end_time >= "2026-04-05T18:30:00.000Z"')
    assert len(fake.filters('heart-rate')) == 180  # one local day per request
    assert pg.execute("SELECT resp_bpm FROM daily_metrics WHERE user_id = %s AND day = '2026-04-10'", (user,)).fetchone()[0] == 13
    assert pg.execute("SELECT steps FROM daily_metrics WHERE user_id = %s AND day = '2026-10-01'", (user,)).fetchone()[0] == 9000
    assert count(pg, 'hrv_samples', user) == 12 and count(pg, 'activity_level_intervals', user) == 1
    assert pg.execute('SELECT day FROM sleep_rhr WHERE user_id = %s', (user,)).fetchone()[0] == date(2026, 10, 1)
    totals = {t: count(pg, t, user) for t in ('daily_metrics', 'sleep_sessions', 'exercises', 'hr_days', 'hrv_samples')}
    clear_dirty(pg, user)

    clock.t += 20 * 60 * 1000
    fake.calls.clear()
    assert src.pull(pg, user) == {'changed': False}
    assert {t: count(pg, t, user) for t in totals} == totals and dirty(pg, user) == []
    # Trailing re-fetch: sleep 30 days back, daily types 3 days, heart rate from the last sample minus an hour.
    assert fake.filters('sleep')[0].startswith('sleep.interval.end_time >= "2026-09-01T18:30:00.000Z"')
    assert fake.filters('daily-respiratory-rate')[0].startswith('daily_respiratory_rate.date >= "2026-09-29"')
    hr_from = fake.filters('heart-rate')[0].split('"')[1]
    assert hr_from == '2026-10-02T04:50:00.000Z'  # last sample 05:50 UTC, minus INTRADAY_OVERLAP_S


def test_one_failing_type_records_a_safe_error_and_the_others_carry_on(pg, user):
    fake, clock = seeded_fake(), Clock()
    fake.fail['exercise'] = 403
    source(fake, clock).pull(pg, user)
    errors = dict(pg.execute('SELECT data_type, last_error FROM sync_state WHERE user_id = %s AND last_error IS NOT NULL',
                             (user,)).fetchall())
    assert errors == {'exercise': '[google] exercise: UNAVAILABLE (HTTP 403)'}
    assert count(pg, 'sleep_sessions', user) == 1


def test_no_paired_device_is_recorded_and_a_missing_grant_syncs_nothing(pg, user):
    fake, clock = seeded_fake(), Clock()
    fake.devices = {}
    source(fake, clock).pull(pg, user)
    assert pg.execute("SELECT last_error FROM sync_state WHERE user_id = %s AND data_type = 'paired-devices'",
                      (user,)).fetchone()[0] == '[google] paired-devices: NO_PAIRED_DEVICE'
    stranger = pg.execute("INSERT INTO users (google_health_user_id) VALUES ('h-9') RETURNING user_id").fetchone()[0]
    fake.calls.clear()
    assert source(fake, clock).pull(pg, stranger) == {'changed': False} and fake.calls == []


def test_an_interrupted_backfill_resumes_from_its_last_committed_chunk(pg, user):
    fake, clock = seeded_fake(), Clock()
    calls = []

    def failing(request):
        if '/heart-rate/' in request.url.path:
            calls.append(request)
            if len(calls) > 40:
                return json_response({'error': {'status': 'PERMISSION_DENIED'}}, 403)
        return None
    fake.intercept = failing
    source(fake, clock).pull(pg, user)
    done, err, through = pg.execute(
        "SELECT backfill_days_done, last_error, extract(epoch FROM synced_through)::bigint FROM sync_state "
        "WHERE user_id = %s AND data_type = 'heart-rate'", (user,)).fetchone()
    assert done == 40 and err == '[google] heart-rate: PERMISSION_DENIED (HTTP 403)'
    assert through == lm('2026-04-06') + 40 * 86400  # the last committed day's end
    assert pg.execute('SELECT count(*) FROM sleep_rhr WHERE user_id = %s', (user,)).fetchone()[0] == 0
    fake.intercept = None
    fake.calls.clear()
    source(fake, clock).pull(pg, user)
    hr_filters = fake.filters('heart-rate')
    assert hr_filters[0].split('"')[1] == '2026-05-15T18:30:00.000Z' and len(hr_filters) == 140
    assert pg.execute("SELECT backfill_days_done, last_error FROM sync_state WHERE user_id = %s AND data_type = 'heart-rate'",
                      (user,)).fetchone() == (BACKFILL_DAYS, None)
    assert pg.execute('SELECT count(*) FROM sleep_rhr WHERE user_id = %s', (user,)).fetchone()[0] == 1


def test_the_live_heart_rate_pull_starts_at_the_newest_sample_minus_10_minutes(pg, user):
    fake, clock = seeded_fake(), Clock()
    src = source(fake, clock)
    src.pull_heart_rate(pg, user)
    assert fake.filters('heart-rate') == [
        'heart_rate.sample_time.physical_time >= "2026-10-01T18:30:00.000Z" AND '
        'heart_rate.sample_time.physical_time < "2026-10-02T06:00:00.000Z"']
    fake.calls.clear()
    src.pull_heart_rate(pg, user)
    assert fake.filters('heart-rate')[0].split('"')[1] == '2026-10-02T05:40:00.000Z'
    # No retries: a 429 raises at once.
    fake.api = lambda r: json_response({}, 429)
    with pytest.raises(GoogleError) as err:
        src.pull_heart_rate(pg, user)
    assert err.value.status == 429


def test_jobs_keep_pulses_order_with_the_ojas_jobs_after_heart_rate():
    keys = [j.key for j in JOBS]
    assert keys.index('sleep') < keys.index('heart-rate') < keys.index('heart-rate-variability') < keys.index('activity-level')
    assert keys.index('activity-level') < keys.index('distance')


def test_hrv_relists_recent_nights_and_older_nights_only_while_they_have_no_samples(pg, user):
    fake, clock = FakeGoogle(), Clock()
    w = Writer(TZ, user)
    w.write(pg, Job('sleep', 'sleep', 'sleep'), [night('old', '2026-09-20', main=True), night('late', '2026-09-21', main=True),
                                                 night('new', '2026-10-01', main=True)],
            TimeWindow(lm('2026-09-01'), lm('2026-10-02')))
    start = lm('2026-09-20')
    fake.points['heart-rate-variability'] = [hrv_point(start + 600, 40)]  # only the old night has HRV
    client = source(fake, clock)._client(pg, user)
    win, recent = TimeWindow(lm('2026-09-02'), lm('2026-10-02')), lm('2026-09-29')
    w.write_hrv(pg, w.fetch_hrv(pg, client, win, recent))
    assert len(fake.filters('heart-rate-variability')) == 3  # one request per night (these start at local midnight)
    fake.calls.clear()
    w.fetch_hrv(pg, client, win, recent)
    # The old night has samples and is not recent: skipped. The late night (none yet; it starts 09-20 18:30 UTC) and
    # the recent one are listed.
    assert sorted({f.split('"')[1][:10] for f in fake.filters('heart-rate-variability')}) == ['2026-09-20', '2026-09-30']


def test_a_cancelled_run_stops_at_its_next_request_and_keeps_what_it_committed(pg, user):
    import threading
    fake, clock = seeded_fake(), Clock()
    cancel = threading.Event()
    served = []

    def stop_after_some(request):
        if '/heart-rate/' in request.url.path:
            served.append(request)
            if len(served) == 10:
                cancel.set()
        return None
    fake.intercept = stop_after_some
    GoogleSource(GOOGLE, TZ, http=fake.client(), sleep=clock.sleep, now=clock.now, cancel=cancel).pull(pg, user)
    assert len(served) == 10
    done, err = pg.execute("SELECT backfill_days_done, last_error FROM sync_state WHERE user_id = %s AND data_type = 'heart-rate'",
                           (user,)).fetchone()
    assert done == 10 and err == '[google] cancelled'
