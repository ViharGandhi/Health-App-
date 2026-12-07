"""backend/sync client, catalogue and time helpers (ports of pulse's client.test.ts and time.test.ts cases).

Request tests use the Postgres test database (the client reads its grant from oauth_tokens); no network.
"""
import gzip
import hashlib
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import parse_qs

import httpx
import pytest

from sync import client as client_mod
from sync.catalogue import DATA_TYPES
from sync.client import GoogleClient, TimeWindow, archive_page, build_filter, local_windows, parse_paired_devices, \
    prune_raw_payloads
from sync.oauth import Google, GoogleError, save_login_grant
from sync.time import add_days, from_wall, local_day, local_midnight, local_minutes, wall
from sync_testing import NOW_MS, T, TZ, Clock, FakeGoogle, json_response

GOOGLE = Google('cid', 'csecret')


def lm(day, tz=TZ):
    return local_midnight(day, tz)


def utc(text):
    return int(datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp())


# --- Catalogue and local days ----------------------------------------------------------------------

def test_every_listable_type_has_a_member_and_only_rollup_types_lack_one():
    for type_id, t in DATA_TYPES.items():
        assert t.member is not None or t.daily_roll_up, type_id
        assert t.max_days > 0
    assert (DATA_TYPES['total-calories'].member, DATA_TYPES['total-calories'].daily_roll_up,
            DATA_TYPES['total-calories'].max_days) == (None, True, 14)
    assert DATA_TYPES['heart-rate'].max_days == 14
    assert DATA_TYPES['sleep'].page_size == DATA_TYPES['exercise'].page_size == 25
    assert DATA_TYPES['activity-level'].member == 'interval.civil_start_time'


def test_local_day_and_midnight_use_the_zone_not_utc():
    assert lm('2026-09-10') == utc('2026-09-09T18:30:00Z')
    assert local_day(utc('2026-09-09T19:00:00Z'), TZ) == '2026-09-10'


@pytest.mark.parametrize('tz', ['UTC', 'Asia/Kolkata', 'Asia/Kathmandu', 'America/St_Johns', 'Europe/London',
                                'America/New_York', 'America/Santiago', 'America/Havana', 'Atlantic/Azores',
                                'Australia/Lord_Howe', 'Pacific/Chatham'])
def test_day_boundaries_hold_around_every_offset_change(tz):
    def noon_offset(d):
        s = utc(f'{d}T12:00:00Z')
        return wall(s, tz).as_utc - s

    def check(d):
        m, nxt = lm(d, tz), lm(add_days(d, 1), tz)
        assert local_day(m, tz) == d and local_day(m - 1, tz) == add_days(d, -1)
        assert m % 900 == 0  # the sync writer's day_of cache relies on the 15-minute grid
        hours = (nxt - m) / 3600
        assert abs(hours - 24) <= 3 and (hours * 4).is_integer()
        assert [local_minutes(m, tz), local_minutes(nxt - 60, tz)] == [0, hours * 60 - 1]

    d, today = '2024-01-01', noon_offset('2024-01-01')
    for i in range(3 * 366):
        tomorrow = noon_offset(add_days(d, 1))
        if today != tomorrow:
            for k in (-1, 0, 1, 2):
                check(add_days(d, k))
        elif i % 30 == 0:
            check(d)
        today, d = tomorrow, add_days(d, 1)


def test_from_wall_reads_a_civil_time_in_the_zone():
    assert from_wall('2026-09-10T00:00', TZ) == lm('2026-09-10')
    assert from_wall('2026-09-10T07:30:15', TZ) == lm('2026-09-10') + 7 * 3600 + 30 * 60 + 15


def test_a_30_day_window_splits_into_14_14_2_local_days():
    assert local_windows(lm('2026-09-01'), lm('2026-10-01'), 14, TZ) == [
        TimeWindow(lm('2026-09-01'), lm('2026-09-15')),
        TimeWindow(lm('2026-09-15'), lm('2026-09-29')),
        TimeWindow(lm('2026-09-29'), lm('2026-10-01')),
    ]


def test_a_mid_day_start_ends_its_first_window_at_the_next_local_midnight():
    start = lm('2026-09-10') + 10 * 3600
    assert local_windows(start, lm('2026-09-12') + 60, 1, TZ) == [
        TimeWindow(start, lm('2026-09-11')),
        TimeWindow(lm('2026-09-11'), lm('2026-09-12')),
        TimeWindow(lm('2026-09-12'), lm('2026-09-12') + 60),
    ]


def test_day_windows_follow_local_midnight_across_dst():
    tz = 'Europe/London'  # clocks go forward on 2026-03-29
    w = local_windows(lm('2026-03-28', tz), lm('2026-03-31', tz), 1, tz)
    assert [(x.end - x.start) / 3600 for x in w] == [24, 23, 24]
    assert [local_day(x.start, tz) for x in w] == ['2026-03-28', '2026-03-29', '2026-03-30']


def test_an_empty_or_reversed_range_has_no_windows():
    assert local_windows(100, 100, 14, TZ) == [] and local_windows(200, 100, 14, TZ) == []


# --- Filters ----------------------------------------------------------------------------------------

DAY = TimeWindow(lm('2026-09-10'), lm('2026-09-11'))


def test_filters_per_member():
    assert build_filter('daily-resting-heart-rate', 'date', DAY, TZ) == (
        'daily_resting_heart_rate.date >= "2026-09-10" AND daily_resting_heart_rate.date < "2026-09-11"')
    # A date window ending mid-day still includes that day.
    assert build_filter('daily-heart-rate-variability', 'date', TimeWindow(DAY.start, DAY.start + 36000), TZ) == (
        'daily_heart_rate_variability.date >= "2026-09-10" AND daily_heart_rate_variability.date < "2026-09-11"')
    assert build_filter('sleep', 'interval.end_time', DAY, TZ) == (
        'sleep.interval.end_time >= "2026-09-09T18:30:00.000Z" AND sleep.interval.end_time < "2026-09-10T18:30:00.000Z"')
    assert build_filter('exercise', 'interval.civil_start_time', DAY, TZ) == (
        'exercise.interval.civil_start_time >= "2026-09-10T00:00:00" AND '
        'exercise.interval.civil_start_time < "2026-09-11T00:00:00"')
    assert build_filter('electrocardiogram', 'interval.start_time', DAY, TZ) == (
        'electrocardiogram.interval.start_time >= "2026-09-09T18:30:00.000Z"')
    assert build_filter('heart-rate-variability', 'sample_time.physical_time', DAY, TZ) == (
        'heart_rate_variability.sample_time.physical_time >= "2026-09-09T18:30:00.000Z" AND '
        'heart_rate_variability.sample_time.physical_time < "2026-09-10T18:30:00.000Z"')


def test_parse_paired_devices_says_none_only_for_the_documented_empty_list():
    assert parse_paired_devices('{"pairedDevices": [{}]}') == 'some'
    assert parse_paired_devices('{}') == 'none'
    for body in ('[]', 'null', 'nope', '{"pairedDevices": {}}', '{"other": 1}'):
        assert parse_paired_devices(body) == 'unknown'


# --- Requests (Postgres for the grant) -----------------------------------------------------------------

@pytest.fixture
def key(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv('HEALTH_CREDENTIAL_KEY', Fernet.generate_key().decode())


@pytest.fixture
def user(pg, key):
    return save_login_grant(pg, 'health-1', {'access_token': 'at-1', 'refresh_token': 'rt-1', 'expires_in': 3600},
                            now=lambda: NOW_MS)


def setup(pg, user, api=None, token=None):
    fake, clock = FakeGoogle(), Clock()
    if api is not None:
        fake.api = api
    if token is not None:
        fake.token = token
    return GoogleClient(pg, user, GOOGLE, TZ, http=fake.client(), sleep=clock.sleep, now=clock.now), fake, clock


def auth(request):
    return request.headers['authorization']


def test_list_sends_member_and_page_size_and_follows_page_tokens(pg, user):
    pages = iter([{'dataPoints': [1, 2], 'nextPageToken': 'p2'}, {'dataPoints': [3]}])
    c, fake, _ = setup(pg, user, api=lambda r: json_response(next(pages)))
    assert c.list('sleep', DAY.start, DAY.end) == [1, 2, 3]
    first, second = fake.api_calls()
    assert first.url.path == '/v4/users/me/dataTypes/sleep/dataPoints'
    q1, q2 = parse_qs(first.url.query.decode()), parse_qs(second.url.query.decode())
    assert q1['pageSize'] == ['25'] and 'pageToken' not in q1 and q2['pageToken'] == ['p2']
    assert q1['filter'][0].startswith('sleep.interval.end_time >=')
    assert auth(first) == 'Bearer at-1'
    # Sleep pages are archived; heart rate is not.
    assert pg.execute('SELECT count(*) FROM raw_payloads WHERE user_id = %s', (user,)).fetchone()[0] == 2
    c2, _, _ = setup(pg, user, api=lambda r: json_response({'dataPoints': [1]}))
    c2.list('heart-rate', DAY.start, DAY.end)
    assert pg.execute("SELECT count(*) FROM raw_payloads WHERE type = 'heart-rate'").fetchone()[0] == 0


def test_a_30_day_heart_rate_list_is_three_windows(pg, user):
    c, fake, _ = setup(pg, user, api=lambda r: json_response({}))
    c.list('heart-rate', lm('2026-09-01'), lm('2026-10-01'))
    assert [f.split('"')[1] for f in fake.filters('heart-rate')] == [
        '2026-08-31T18:30:00.000Z', '2026-09-14T18:30:00.000Z', '2026-09-28T18:30:00.000Z']


def test_an_empty_body_is_no_data_and_a_wrong_envelope_is_an_error(pg, user):
    c, _, _ = setup(pg, user, api=lambda r: json_response({}))
    assert c.list('sleep', DAY.start, DAY.end) == []
    c, _, _ = setup(pg, user, api=lambda r: json_response({'dataPoints': {'not': 'a list'}}))
    with pytest.raises(GoogleError) as err:
        c.list('sleep', DAY.start, DAY.end)
    assert (err.value.code, err.value.status) == ('bad_response', 200)


def test_refuses_a_rollup_only_type_and_stops_at_the_page_cap(pg, user, monkeypatch):
    c, _, _ = setup(pg, user, api=lambda r: json_response({'dataPoints': [], 'nextPageToken': 'again'}))
    with pytest.raises(GoogleError, match='unsupported_action'):
        c.list('total-calories', DAY.start, DAY.end)
    monkeypatch.setattr(client_mod, 'MAX_PAGES', 3)
    with pytest.raises(GoogleError, match='too_many_pages'):
        c.list('heart-rate', DAY.start, DAY.end)


def test_archive_dedupes_unchanged_bodies_stores_gzip_and_prunes_old_pages(pg, user):
    assert archive_page(pg, user, 'sleep', DAY.start, DAY.end, '{"a":1}', T)
    assert not archive_page(pg, user, 'sleep', DAY.start, DAY.end, '{"a":1}', T)
    assert archive_page(pg, user, 'sleep', DAY.start, DAY.end, '{"a":2}', T - 8 * 86400)
    body_hash, gz = pg.execute("SELECT body_hash, gz_body FROM raw_payloads WHERE user_id = %s ORDER BY id LIMIT 1",
                               (user,)).fetchone()
    assert gzip.decompress(gz) == b'{"a":1}' and body_hash == hashlib.sha256(b'{"a":1}').hexdigest()
    assert prune_raw_payloads(pg, user, T) == 1
    assert pg.execute('SELECT count(*) FROM raw_payloads WHERE user_id = %s', (user,)).fetchone()[0] == 1


# --- Retries, Retry-After, auth -----------------------------------------------------------------------

def sequence(*responses):
    it = iter(responses)

    def api(request):
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return r
    return api


def test_429_with_retry_after_waits_that_long_then_retries(pg, user):
    c, fake, clock = setup(pg, user, api=sequence(json_response({}, 429, {'retry-after': '2'}), json_response({})))
    c.list('heart-rate', DAY.start, DAY.end)
    assert 2000 in clock.sleeps and len(fake.api_calls()) == 2


def test_429_asking_for_more_than_a_minute_fails_the_job_at_once(pg, user):
    body = {'error': {'status': 'RESOURCE_EXHAUSTED', 'message': 'quota text'}}
    c, fake, clock = setup(pg, user, api=sequence(json_response(body, 429, {'retry-after': '120'})))
    with pytest.raises(GoogleError) as err:
        c.list('heart-rate', DAY.start, DAY.end)
    assert str(err.value) == '[google] heart-rate: RESOURCE_EXHAUSTED (HTTP 429)'
    assert len(fake.api_calls()) == 1 and 120_000 not in clock.sleeps


def test_429_with_an_http_date_retry_after_waits_until_then(pg, user):
    when = format_datetime(datetime.fromtimestamp(NOW_MS / 1000 + 30, timezone.utc), usegmt=True)
    c, _, clock = setup(pg, user, api=sequence(json_response({}, 429, {'retry-after': when}), json_response({})))
    c.list('heart-rate', DAY.start, DAY.end)
    assert any(29_000 <= s <= 30_000 for s in clock.sleeps), clock.sleeps


def test_5xx_and_network_failures_back_off_exponentially_then_give_up_with_the_status(pg, user):
    boom = httpx.ConnectError('down')
    c, _, clock = setup(pg, user, api=sequence(json_response({}, 503), boom, json_response({})))
    c.list('heart-rate', DAY.start, DAY.end)
    assert [s for s in clock.sleeps if s >= 1000] == [1000, 2000]
    c, fake, clock = setup(pg, user, api=lambda r: json_response({'error': {'status': 'UNAVAILABLE'}}, 503))
    with pytest.raises(GoogleError) as err:
        c.list('heart-rate', DAY.start, DAY.end)
    assert (err.value.code, err.value.status, len(fake.api_calls())) == ('UNAVAILABLE', 503, 5)
    assert [s for s in clock.sleeps if s >= 1000] == [1000, 2000, 4000, 8000]
    c, fake, _ = setup(pg, user, api=lambda r: (_ for _ in ()).throw(httpx.ReadTimeout('slow')))
    with pytest.raises(GoogleError, match='network'):
        c.list('heart-rate', DAY.start, DAY.end)
    assert len(fake.api_calls()) == 5


def test_401_refreshes_once_and_retries_with_the_new_token(pg, user):
    c, fake, _ = setup(pg, user, api=sequence(json_response({}, 401), json_response({})))
    c.list('heart-rate', DAY.start, DAY.end)
    first, second = fake.api_calls()
    assert (auth(first), auth(second)) == ('Bearer at-1', 'Bearer at-2')
    token_calls = [r for r in fake.calls if r.url.host == 'oauth2.googleapis.com']
    assert len(token_calls) == 1 and b'grant_type=refresh_token' in token_calls[0].content


def test_a_second_401_is_auth_revoked_and_marks_the_grant_revoked(pg, user):
    c, fake, _ = setup(pg, user, api=lambda r: json_response({}, 401))
    with pytest.raises(GoogleError) as err:
        c.list('heart-rate', DAY.start, DAY.end)
    assert (err.value.code, err.value.status) == ('auth_revoked', 401)
    assert pg.execute('SELECT revoked_at IS NOT NULL FROM oauth_tokens WHERE user_id = %s', (user,)).fetchone()[0]
    with pytest.raises(GoogleError, match='auth_revoked'):
        c.list('heart-rate', DAY.start, DAY.end)
    assert len(fake.api_calls()) == 2


def test_an_expired_token_is_refreshed_before_the_request(pg, user):
    c, fake, clock = setup(pg, user, api=lambda r: json_response({}))
    clock.t += 3600 * 1000
    c.list('heart-rate', DAY.start, DAY.end)
    assert auth(fake.api_calls()[0]) == 'Bearer at-2'


def test_a_failing_requests_error_holds_status_and_code_only(pg, user):
    body = {'error': {'status': 'PERMISSION_DENIED', 'message': 'secret body text at-1'}}
    c, _, _ = setup(pg, user, api=lambda r: json_response(body, 403))
    with pytest.raises(GoogleError) as err:
        c.list('heart-rate', DAY.start, DAY.end)
    assert str(err.value) == '[google] heart-rate: PERMISSION_DENIED (HTTP 403)'
    free_text = {'error': {'status': 'not an enum, with spaces'}}
    c, _, _ = setup(pg, user, api=lambda r: json_response(free_text, 400))
    with pytest.raises(GoogleError) as err:
        c.list('heart-rate', DAY.start, DAY.end)
    assert err.value.code == 'http_400'
    reason = {'error': {'status': 'FAILED_PRECONDITION', 'details': [{'reason': 'ACCOUNT_NOT_LINKED'}]}}
    c, _, _ = setup(pg, user, api=lambda r: json_response(reason, 400))
    with pytest.raises(GoogleError, match='ACCOUNT_NOT_LINKED'):
        c.list('heart-rate', DAY.start, DAY.end)


def test_requests_are_spaced_250_ms_apart(pg, user):
    c, _, clock = setup(pg, user, api=lambda r: json_response({}))
    for _ in range(3):
        c.list('heart-rate', DAY.start, DAY.end)
    assert clock.sleeps == [250, 250]


def test_daily_rollup_posts_civil_ranges_of_at_most_14_days_with_an_exclusive_end(pg, user):
    seen = []

    def api(request):
        seen.append(request.read().decode())
        return json_response({'rollupDataPoints': [{'n': len(seen)}]})
    c, fake, _ = setup(pg, user, api=api)
    assert c.daily_roll_up('steps', '2026-09-01', '2026-10-01') == [{'n': 1}, {'n': 2}, {'n': 3}]
    assert all(r.method == 'POST' and r.url.path.endswith('/steps/dataPoints:dailyRollUp') for r in fake.api_calls())
    assert '"start": {"date": {"year": 2026, "month": 9, "day": 15}}' in seen[1]
    assert '"end": {"date": {"year": 2026, "month": 10, "day": 1}}' in seen[2]
    with pytest.raises(GoogleError, match='unsupported_action'):
        c.daily_roll_up('sleep', '2026-09-01', '2026-09-02')


def test_only_fitbit_wearable_points_are_kept():
    from sync.client import fitbit_only
    points = [{'dataSource': {'platform': 'FITBIT'}, 'v': 1}, {'dataSource': {'platform': 'HEALTH_KIT'}, 'v': 2},
              {'dataSource': {'platform': 'HEALTH_CONNECT'}, 'v': 3}, {'v': 4}]
    assert [p['v'] for p in fitbit_only(points)] == [1, 4]
