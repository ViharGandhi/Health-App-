import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from awake_heart_rate import calculate_awake_hr, collect_awake_hr, previous_awake_hr, read_baseline
from sleepscore import SleepCalculator

# The fake clients here are not Postgres; pulse's stored features use their defaults.
pytestmark = pytest.mark.usefixtures('pulse_store_stub')

DAY = date(2026, 10, 14)
TZ = ZoneInfo('Asia/Calcutta')


def stamp(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ).isoformat()


def interval(start, end):
    return {'startTime': start, 'endTime': end, 'startUtcOffset': '19800s', 'endUtcOffset': '19800s'}


def sleep(start=None, end=None, nap=False):
    return {'name': 'main' if not nap else 'nap', 'sleep': {
        'interval': interval(start or stamp(23, day=DAY-timedelta(days=1)), end or stamp(6)),
        'metadata': {'mainSleep': not nap, 'nap': nap, 'processed': True}}}


def hr(hour, value, minute=0):
    return {'heartRate': {'sampleTime': {'physicalTime': stamp(hour, minute)}, 'beatsPerMinute': value}}


def test_raw_mean_excludes_all_exercises_sleep_and_cutoff():
    readings = [hr(5, 50), hr(6, 70), hr(7, 180), hr(8, 80), hr(13, 55),
                hr(17, 160), hr(18, 90), hr(21, 100), hr(22, 200)]
    sleeps = [sleep(), sleep(stamp(12), stamp(14), True)]
    activities = [{'exercise': {'interval': interval(stamp(a), stamp(b))}} for a, b in [(7, 8), (17, 18)]]
    result = calculate_awake_hr(DAY, TZ, readings, sleeps, activities)
    assert result['value'] == 85
    assert result['sample_count'] == 4
    assert result['excluded_sleep_samples'] == 1
    assert result['excluded_activity_samples'] == 2
    assert result['wake_time'] == datetime.fromisoformat(stamp(6)).astimezone(ZoneInfo('UTC')).isoformat()


def test_duplicates_conflicts_invalid_values_and_empty_data():
    result = calculate_awake_hr(DAY, TZ, [hr(6, 70), hr(6, 70), hr(8, 90), hr(8, 100),
        hr(9, True), hr(10, float('nan')), hr(11, 0)], [sleep()], [])
    assert result['sample_count'] == 1 and result['value'] == 70
    assert calculate_awake_hr(DAY, TZ, [], [sleep()], [])['status'] == 'no_readings'
    assert calculate_awake_hr(DAY, TZ, [hr(8, 90)], [], [])['status'] == 'no_main_sleep'


def test_post_wake_tail_is_awake_and_main_sleep_beats_nap():
    main = sleep(end=stamp(6, 15))
    main['sleep']['summary'] = {'minutesAfterWakeUp': 15}
    result = calculate_awake_hr(DAY, TZ, [hr(6, 80), hr(6, 60, 10), hr(14, 100)],
        [main, sleep(stamp(12), stamp(14), True)], [])
    assert result['sample_count'] == 3
    assert result['value'] == 80


def account(pg, synced=True):
    """A user with a live grant whose heart rate, sleep and exercise have synced past DAY's 22:00 (or not)."""
    from sync.sync import set_state
    user = pg.execute("INSERT INTO users (google_health_user_id, time_zone) VALUES ('awake-hr', 'Asia/Calcutta') "
                      'RETURNING user_id').fetchone()[0]
    pg.execute("INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) "
               "VALUES (%s, '\\x00', 'k', now())", (user,))
    if synced:
        after = datetime.fromisoformat(stamp(23)).timestamp()
        for key in ('heart-rate', 'sleep', 'exercise'):
            set_state(pg, user, key, synced_through=after)
        bucket = datetime.fromtimestamp(after, ZoneInfo('UTC'))
        pg.execute('INSERT INTO hr_days (user_id, bucket, offsets, values, utc_offset_min) VALUES (%s, %s, %s, %s, %s)',
                   (user, bucket.date(), [bucket.hour * 3600 + bucket.minute * 60], [60], [330]))
    return user


def client_fixture(user):
    client = SimpleNamespace(user_id=user, strain_timezone=TZ, _points=AsyncMock())
    def fetch(kind, expression, **kwargs):
        return {'heart-rate': [hr(6, 80), hr(8, 100)], 'sleep': [sleep()], 'exercise': []}[kind]
    client._points.side_effect = fetch
    return client


def test_persistence_previous_date_and_force(pg):
    async def run():
        user = account(pg)
        client = client_fixture(user)
        now = datetime.fromisoformat(stamp(22))
        result = await collect_awake_hr(client, DAY, now=now)
        assert result['value'] == 90
        assert await previous_awake_hr(client, DAY) is None
        assert (await previous_awake_hr(client, DAY + timedelta(days=1)))['value'] == 90
        assert read_baseline(pg, user + 1, DAY, TZ) is None
        await collect_awake_hr(client, DAY, now=now)
        assert client._points.await_count == 3
        await collect_awake_hr(client, DAY, now=now, force=True)
        assert client._points.await_count == 6
        assert SleepCalculator.compute_hr_dip_score(72, result['value']) == pytest.approx(80)
        assert await previous_awake_hr(SimpleNamespace(strain_timezone=TZ), DAY + timedelta(days=1)) is None
    asyncio.run(run())


def test_before_22_unsynced_inputs_and_failed_reads_never_finalize(pg):
    async def run():
        client = client_fixture(account(pg, synced=False))
        with pytest.raises(ValueError, match='22:00'):
            await collect_awake_hr(client, DAY, now=datetime.fromisoformat(stamp(21, 59)))
        with pytest.raises(ValueError, match='not synced'):
            await collect_awake_hr(client, DAY, now=datetime.fromisoformat(stamp(23)))
        assert client._points.await_count == 0
        pg.execute('DELETE FROM users')
        client = client_fixture(account(pg))
        client._points.side_effect = RuntimeError('storage failure')
        with pytest.raises(RuntimeError):
            await collect_awake_hr(client, DAY, now=datetime.fromisoformat(stamp(22)))
        assert read_baseline(pg, client.user_id, DAY, TZ) is None
    asyncio.run(run())


def test_stored_point_filters(pg):
    async def run():
        client = client_fixture(account(pg))
        await collect_awake_hr(client, DAY, now=datetime.fromisoformat(stamp(22)))
        calls = client._points.await_args_list
        assert 'heart_rate.sample_time.civil_time' in calls[0].args[1]
        assert '2026-10-14T22:00:00' in calls[0].args[1]
        assert calls[1].kwargs['reconcile'] is False
        assert '2026-10-13' in calls[2].args[1]
    asyncio.run(run())


@pytest.mark.parametrize('hour,expected_days', [(21, [DAY]), (22, [DAY, DAY + timedelta(days=1)])])
def test_scheduler_runs_every_grant_in_its_zone_from_22(pg, hour, expected_days):
    from awake_hr_scheduler import run_due
    user = account(pg)
    with patch('awake_hr_scheduler.collect_awake_hr', AsyncMock()) as collect:
        asyncio.run(run_due(datetime.fromisoformat(stamp(hour, day=DAY+timedelta(days=1)))))
    assert [call.args[1] for call in collect.await_args_list] == expected_days
    assert {call.args[0].user_id for call in collect.await_args_list} == {user}
    assert collect.await_args.args[0].strain_timezone == TZ
    pg.execute('UPDATE oauth_tokens SET revoked_at = now()')
    with patch('awake_hr_scheduler.collect_awake_hr', AsyncMock()) as collect:
        asyncio.run(run_due(datetime.fromisoformat(stamp(hour, day=DAY+timedelta(days=1)))))
    assert collect.await_count == 0


def test_recalculation_endpoint_uses_yesterday_and_returns_new_score():
    import main
    from fastapi.testclient import TestClient
    client = SimpleNamespace(user_id=1, strain_timezone=TZ)
    expected = SimpleNamespace(model_dump=lambda: {'score': 88, 'waking_hr': 90})
    inputs = SimpleNamespace(for_tonight=lambda day: None)
    with patch('main._get_token', AsyncMock(return_value='test')), patch('main._health_client', return_value=client), \
         patch('awake_heart_rate.collect_awake_hr', AsyncMock(return_value={'value': 90})) as collect, \
         patch('main._load_sleep_need_inputs', AsyncMock(return_value=inputs)), \
         patch('main._compute_real_sleep', AsyncMock(return_value=expected)):
        response = TestClient(main.app).post('/api/sleep/awake-heart-rate/recalculate?sleep_date=2026-10-15')
    assert response.status_code == 200
    assert response.json()['sleep']['score'] == 88
    assert collect.await_args.args[1] == DAY
    assert collect.await_args.kwargs['force'] is True
