"""The app's /api/stress presentation of pulse's Stress Monitor (stress_monitor.py). The algorithm itself is tested
in test_pulse_scoring.py; storage and the Postgres path in test_pulse_days.py."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import pulse_days
from stress_monitor import category, day_points, present_day, stress_monitor

UTC = timezone.utc
DAY = date(2026, 10, 10)


def _day(scores, hr, stress=None, day=DAY, tz=UTC):
    d = pulse_days.Day(day, *pulse_days.bounds(day, tz))
    n = round((d.end - d.start) / 60)
    d.minute_hr = hr + [None] * (n - len(hr))
    d.stress_minutes = scores + [None] * (n - len(scores))
    d.hr_count = sum(v is not None for v in hr)
    d.stress = stress or {}
    return d


def test_categories_are_pulse_bands():
    assert [category(v) for v in [0, .999, 1, 1.999, 2, 3]] == ['low', 'low', 'medium', 'medium', 'high', 'high']


def test_points_are_scored_minutes_and_labelled_unscored_runs():
    # 0-1 sleep, 2 scored, 3 workout, 4 moving (HR, not scored), 5-6 no HR, 7 scored.
    d = _day([None, None, 1.25, None, None, None, None, 2.5], [55, 56, 70, 120, 90, None, None, 72],
             {'reference_hr': 65})
    start = d.start
    sleeps, workouts = [(start - 3600, start + 120)], [(start + 180, start + 240)]
    points = day_points(d, start + 8 * 60, UTC, sleeps, workouts)
    rows = [((p['start'].timestamp() - start) / 60, (p['end'].timestamp() - start) / 60, p['score'], p['state'],
             p['reason'], p['hr']) for p in points]
    assert rows == [(0, 2, None, 'SLEEP', None, None), (2, 3, 1.25, 'STILL', None, 70.0),
                    (3, 5, None, 'ACTIVE', 'exercise_recovery', None), (5, 7, None, 'GAP', 'missing_hr', None),
                    (7, 8, 2.5, 'STILL', None, 72.0)]
    assert all(p['source'] == ('hr_only' if p['score'] is not None else 'unavailable') for p in points)
    # Without any reference heart rate, minutes with HR wait for the baseline.
    assert day_points(_day([None], [70]), start + 60, UTC, [], [])[0]['reason'] == 'baseline_building'
    assert day_points(pulse_days.Day(DAY, *pulse_days.bounds(DAY, UTC)), start + 60, UTC, [], []) == []


def test_day_totals_come_from_pulse_and_account_for_elapsed_time():
    d = _day([0.5, 1.5], [60, 61], {'low_min': 1, 'medium_min': 1, 'high_min': 0, 'average': 1.0049, 'provisional': False,
                                    'latest': {'ts': pulse_days.bounds(DAY, UTC)[0] + 60, 'value': 1.5},
                                    'baseline_days': 9, 'baseline_status': 'trusted', 'reference_hr': 60.5,
                                    'longest_high': None, 'hourly': [None] * 24})
    now = d.start + 10 * 60
    result = present_day(d, UTC, now, [], points=True, demo=False)
    assert result['minutes'] == {'low': 1, 'medium': 1, 'high': 0}
    assert (result['scored_minutes'], result['elapsed_minutes'], result['unscored_minutes']) == (2, 10, 8)
    assert result['coverage'] == .2 and result['average'] == 1.0 == result['non_activity_stress']
    assert (result['latest_score'], result['latest_level'], result['stale']) == (1.5, 'medium', False)
    assert result['latest_at'].timestamp() == d.start + 120
    assert (result['status'], result['baseline_days'], result['baseline_mode'], result['low_confidence']) == \
        ('estimated', 9, 'trusted', False)
    assert result['baseline_leaks'] is False and result['sleep_stress'] is None and result['hrv_samples'] == 0
    assert result['reference_hr'] == 60.5
    assert present_day(d, UTC, now, [], points=False, demo=False)['points'] == []


def test_stale_latest_is_withheld_only_while_the_day_runs():
    d = _day([1.5], [70], {'low_min': 0, 'medium_min': 1, 'high_min': 0, 'average': 1.5,
                           'latest': {'ts': pulse_days.bounds(DAY, UTC)[0], 'value': 1.5}, 'reference_hr': 65})
    live = present_day(d, UTC, d.start + 3600, [], points=True, demo=False)
    assert live['stale'] and live['latest_score'] is None and live['latest_at'].timestamp() == d.start + 60
    past = present_day(d, UTC, d.end + 86400, [], points=True, demo=False)
    assert not past['stale'] and past['latest_score'] == 1.5
    workout = [{'kind': 'activity', 'name': 'Run', 'start': datetime.fromtimestamp(d.start, UTC),
                'end': datetime.fromtimestamp(d.start + 7200, UTC)}]
    assert present_day(d, UTC, d.start + 120, workout, points=True, demo=False)['latest_score'] is None


@pytest.mark.parametrize('day,hours', [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
def test_local_day_accounts_for_dst(day, hours):
    tz = ZoneInfo('Europe/Berlin')
    result = present_day(pulse_days.Day(day, *pulse_days.bounds(day, tz)), tz, datetime(2026, 11, 1, tzinfo=UTC).timestamp(),
                         [], points=True, demo=False)
    assert result['unscored_minutes'] == result['elapsed_minutes'] == hours * 60
    assert result['latest_score'] is result['average'] is None
    assert result['status'] == 'no_hr' and result['points'] == []


def test_demo_scores_synthetic_data_with_pulse_and_never_reads_storage(monkeypatch):
    monkeypatch.setattr(pulse_days, 'load', lambda *a, **k: pytest.fail('demo must not read storage'))
    result = asyncio.run(stress_monitor(None, DAY, UTC, demo=True))
    assert result['is_mock'] and result['validated'] is False and result['model'] == 'pulse-daytime-hr-v1'
    assert len(result['days']) == 7
    for day in result['days']:
        assert day['overlays'] and day['scored_minutes'] > 0 and day['unscored_minutes'] >= 120
        assert sum(day['minutes'].values()) + day['unscored_minutes'] == day['elapsed_minutes']
        assert day['status'] == 'synthetic' and not day['low_confidence']
    current = result['current']
    assert current['points'] and all(d['points'] == [] for d in result['days'][:-1])
    assert all(p['score'] is None or 0 <= p['score'] <= 3 for p in current['points'])
    assert current['latest_score'] is not None and current['reference_hr'] is not None
    assert not current['sleep_hrv_enabled'] and not current['night_context_enabled']
    assert {p['reason'] for p in current['points'] if p['score'] is None} == {None, 'exercise_recovery', 'missing_hr'}
    activities = [o for o in current['overlays'] if o['kind'] == 'activity']
    assert [(o['name'], o['start'].hour) for o in activities] == [('Walking', 9), ('Running', 11)]
    from mock_sleep_stage_ranges import mock_stage_points
    sleep = next(o for o in current['overlays'] if o['kind'] == 'sleep')
    assert sleep['end'] == datetime.fromisoformat(mock_stage_points(DAY, 1)[0]['sleep']['interval']['endTime'])


@pytest.mark.timeout(120)
def test_endpoint_demo_and_input_validation():
    from fastapi.testclient import TestClient
    from main import app
    with TestClient(app) as client:
        headers = {'X-User-Date': '2026-10-09', 'X-User-Timezone': 'Europe/Berlin'}
        response = client.get('/api/stress?demo=true&days=7', headers=headers)
        assert response.status_code == 200
        assert response.json()['current']['date'] == '2026-10-09'
        assert response.json()['is_mock'] and response.json()['timezone'] == 'Europe/Berlin'
        monthly = client.get('/api/stress?demo=true&days=28', headers=headers).json()
        assert len(monthly['days']) == 28
        assert monthly['current']['points'] == response.json()['current']['points']
        assert client.get('/api/stress?days=365').status_code == 422
        assert client.get('/api/stress?demo=true', headers={'X-User-Date': '2099-01-01'}).status_code == 400
