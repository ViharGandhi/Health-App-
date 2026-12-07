import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from health_reader import HealthReader
from health_trends import build_health_response
from sleep_rhr import METHOD, calculate_sleep_rhr
from recovery_analytics import typical_ranges
from recovery_score import recovery_from_history


DAY = date(2026, 10, 14)
NOW = datetime(2026, 10, 14, 9, tzinfo=timezone.utc)


def night():
    def stage(start, end, kind):
        return {'startTime': f'{DAY}T{start}Z', 'endTime': f'{DAY}T{end}Z', 'type': kind}
    return {'name': 'sleep/main', 'sleep': {
        'interval': {'startTime': f'{DAY}T00:00:00Z', 'endTime': f'{DAY}T04:00:00Z',
                     'startUtcOffset': '0s', 'endUtcOffset': '0s'},
        'metadata': {'mainSleep': True, 'processed': True, 'stagesStatus': 'SUCCEEDED'},
        'type': 'STAGES', 'summary': {'minutesAsleep': 210},
        'stages': [stage('00:00:00', '01:00:00', 'LIGHT'),
                   stage('01:00:00', '01:30:00', 'AWAKE'),
                   stage('01:30:00', '02:30:00', 'DEEP'),
                   stage('02:30:00', '04:00:00', 'REM')]}}


def reading(seconds, bpm):
    return {'heartRate': {'sampleTime': {
        'physicalTime': (datetime.combine(DAY, datetime.min.time(), timezone.utc) + timedelta(seconds=seconds)).isoformat(),
        'utcOffset': '0s'}, 'beatsPerMinute': bpm}}


def test_irregular_cadence_is_time_weighted_and_awake_excluded():
    # Support: [8,11] at 40, [11,15] at 80, [15,19] at 100.
    # Large surrounding gaps cannot be counted as hours of measured sleep.
    result = calculate_sleep_rhr(night(), [reading(10, 40), reading(12, 80), reading(18, 100),
                                         reading(9, 40), reading(20, 100), reading(4000, 200)])
    assert result['covered_seconds'] < 180
    assert result['sample_count'] == 5
    assert result['asleep_seconds'] == 210 * 60
    assert result['method'] == METHOD
    # Independently computed nearest-sample cells, clipped at the 30s gap limit.
    assert result['value'] == pytest.approx((40*9.5 + 40*1.5 + 80*4 + 100*4 + 100*31) / 50)


def test_duplicates_and_invalid_samples_do_not_change_result():
    points = [reading(10, 60), reading(12, 70)]
    expected = calculate_sleep_rhr(night(), points)
    assert calculate_sleep_rhr(night(), points + points + [reading(13, True), reading(14, 'nan')]) == expected
    assert calculate_sleep_rhr(night(), [])['value'] is None


def test_short_main_sleep_can_still_have_rhr():
    point = night()
    point['sleep']['interval']['endTime'] = f'{DAY}T01:00:00Z'
    point['sleep']['stages'] = point['sleep']['stages'][:1]
    assert calculate_sleep_rhr(point, [reading(10, 64)])['value'] == 64


def test_baseline_uses_only_saved_calculations_and_excludes_today():
    async def run():
        from sleep_rhr import saved_rhr_points
        saved = saved_rhr_points([(str(DAY - timedelta(days=offset)), {'value': 100 if offset == 0 else 60 + offset})
                                  for offset in range(8)])
        client = HealthReader()
        client._points = AsyncMock(side_effect=lambda kind, *a, **k: saved if kind == 'daily-resting-heart-rate' else [])
        history = await client.get_health_history(DAY - timedelta(days=14), DAY, ('rhr',))
        result = build_health_response(history, [], DAY - timedelta(days=7), DAY, '1W', False)
        assert result.metrics['rhr'][-1].baseline == 64
        assert result.metrics['rhr'][-2].baseline is None
    asyncio.run(run())


def test_recovery_accepts_custom_method_and_excludes_other_methods():
    from test_recovery_score import reference_history, DAY as RECOVERY_DAY
    history = reference_history()
    for point in history['rhr']:
        point['method'] = METHOD
    result = recovery_from_history(history, RECOVERY_DAY)
    assert result.rhr_baseline_days == 60
    assert result.components['z_rhr'] is not None
    assert typical_ranges(history, RECOVERY_DAY)['rhr'] is not None
    for point in history['rhr']:
        if point['date'] != RECOVERY_DAY.isoformat():
            point['method'] = 'WITH_SLEEP'
    assert typical_ranges(history, RECOVERY_DAY)['rhr'] is None
