"""backend/sync/map.py: pure mappers (ports of pulse's map.test.ts cases plus the Ojas additions)."""
from sync.map import (int_, map_activity_levels, map_daily, map_exercises, map_extra, map_heart_rate, map_height,
                      map_hrv, map_records, map_rollup, map_sleep, map_steps_minutes, num, secs)
from sync.time import local_midnight
from sync_testing import TZ, daily_point, exercise_point, hr_point, hrv_point, iso, level_point, rollup_point, \
    sleep_point


def lm(day):
    return local_midnight(day, TZ)


def test_numbers_cast_int64_strings_reject_booleans_and_round_halves_up():
    assert num('42') == 42 and num(' 1.5 ') == 1.5 and num('') is None and num(True) is None and num('nan') is None
    assert int_(2.5) == 3 and int_(-2.5) == -2 and int_('7') == 7
    assert secs('2026-09-10T07:10:00Z') == secs('2026-09-10T12:40:00+05:30') == secs('2026-09-10T07:10:00.999999999Z')
    assert secs('garbage') is None and secs(5) is None


def test_daily_mappers_cast_and_name_our_columns():
    rows = map_daily('daily-heart-rate-variability', [daily_point(
        'dailyHeartRateVariability', '2026-09-10', averageHeartRateVariabilityMilliseconds='41.5',
        deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds=50)], TZ)
    assert rows == [{'day': '2026-09-10', 'hrv_ms': 41.5, 'hrv_deep_ms': 50}]
    rows = map_daily('daily-resting-heart-rate', [daily_point(
        'dailyRestingHeartRate', '2026-09-10', beatsPerMinute='55',
        dailyRestingHeartRateMetadata={'calculationMethod': 'WITH_SLEEP'})], TZ)
    assert rows == [{'day': '2026-09-10', 'google_rhr_bpm': 55, 'rhr_method': 'WITH_SLEEP'}]
    zones = [{'heartRateZoneType': t, 'minBeatsPerMinute': lo, 'maxBeatsPerMinute': hi}
             for t, lo, hi in (('LIGHT', 100, 120), ('MODERATE', 120, 140), ('VIGOROUS', 140, 160), ('PEAK', 160, 190))]
    assert map_daily('daily-heart-rate-zones', [daily_point('dailyHeartRateZones', '2026-09-10', heartRateZones=zones)],
                     TZ)[0]['hr_zones'] == [100, 120, 140, 160, 190]
    zones[1]['minBeatsPerMinute'] = 90  # not increasing
    assert map_daily('daily-heart-rate-zones', [daily_point('dailyHeartRateZones', '2026-09-10', heartRateZones=zones)],
                     TZ)[0]['hr_zones'] is None
    assert map_daily('daily-respiratory-rate', [{'other': {}}], TZ) == []


def test_sample_types_land_on_their_local_day_latest_wins():
    late = {'weight': {'sampleTime': {'physicalTime': '2026-09-09T20:00:00Z'}, 'weightGrams': '70500'}}
    early = {'weight': {'sampleTime': {'physicalTime': '2026-09-09T19:00:00Z'}, 'weightGrams': '71000'}}
    assert map_daily('weight', [late, early], TZ) == [{'day': '2026-09-10', 'weight_kg': 70.5}]


def test_rollups_by_civil_day_skip_days_without_a_value():
    points = [rollup_point('steps', '2026-09-10', countSum='8123'), rollup_point('steps', '2026-09-11'),
              rollup_point('totalCalories', '2026-09-10', kcalSum=2100.5)]
    assert map_rollup('steps', points) == [{'day': '2026-09-10', 'steps': 8123}]
    assert map_rollup('total-calories', points) == [{'day': '2026-09-10', 'calories': 2100.5}]
    zones = rollup_point('timeInHeartRateZone', '2026-09-10', timeInHeartRateZones=[
        {'heartRateZone': 'LIGHT', 'duration': '600s'}, {'heartRateZone': 'MODERATE', 'duration': '300s'},
        {'heartRateZone': 'PEAK', 'duration': '120s'}])
    assert map_rollup('time-in-heart-rate-zone', [zones, rollup_point('timeInHeartRateZone', '2026-09-11')]) == [
        {'day': '2026-09-10', 'light_moderate_min': 15, 'vigorous_peak_min': 2}]


def test_heart_rate_is_band_only_with_its_offset_and_a_repeated_second_keeps_the_last():
    t = lm('2026-09-10') + 3600
    points = [hr_point(t, '61'), hr_point(t, 62), hr_point(t + 1, 70, platform='HEALTH_CONNECT'), hr_point(t + 2, 0),
              {'heartRate': {'sampleTime': {'physicalTime': iso(t + 3)}, 'beatsPerMinute': 64}}]
    assert map_heart_rate(points, TZ) == {t: (62, 330), t + 3: (64, 330)}  # no offset: the zone's


def test_steps_per_minute_take_the_maximum_across_sources_and_spread_long_intervals():
    def step(start, end, n, device):
        return {'dataSource': {'platform': 'FITBIT', 'device': {'displayName': device}},
                'steps': {'interval': {'startTime': iso(start), 'endTime': iso(end)}, 'count': str(n)}}
    m = lm('2026-09-10')
    out = map_steps_minutes([step(m, m + 180, 100, 'band'), step(m, m + 60, 50, 'phone'), step(m, m + 60, 20, 'phone')])
    assert out == {m: 70, m + 60: 33, m + 120: 34}


def test_a_night_maps_to_its_local_wake_day_with_summary_stages_and_our_columns():
    start, end = lm('2026-09-10') - 1800, lm('2026-09-10') + 7 * 3600 + 600  # 23:30 -> 07:10
    stages = [('LIGHT', start, start + 3600), ('DEEP', start + 3600, start + 7200), ('REM', start + 7200, end)]
    sessions, segments = map_sleep([sleep_point('users/1/dataTypes/sleep/dataPoints/a', start, end, stages=stages)], TZ)
    (s,) = sessions
    assert (s['id'], s['day'], s['start_at'], s['end_at'], s['is_main'], s['processed']) == (
        'users/1/dataTypes/sleep/dataPoints/a', '2026-09-10', start, end, True, True)
    assert (s['deep_min'], s['light_min'], s['rem_min'], s['deep_count']) == (60, 60, 340, 1)
    assert (s['start_offset_min'], s['end_offset_min'], s['is_nap'], s['type'], s['period_min']) == (330, 330, False, 'STAGES', 460)
    assert s['raw']['sleep']['interval']['endTime'] == iso(end)
    assert [(g['stage'], g['start_at']) for g in segments] == [('light', start), ('deep', start + 3600), ('rem', start + 7200)]


def test_main_sleep_selection():
    night = (lm('2026-09-10') - 3600, lm('2026-09-10') + 6 * 3600)
    nap = (lm('2026-09-10') + 13 * 3600, lm('2026-09-10') + 14 * 3600)
    long_nap = (lm('2026-09-10') + 10 * 3600, lm('2026-09-10') + 18 * 3600)

    def mains(points):
        return {s['id']: s['is_main'] for s in map_sleep(points, TZ)[0]}
    # A flagged session wins even when shorter.
    assert mains([sleep_point('n', *night, main=True), sleep_point('l', *long_nap)]) == {'n': True, 'l': False}
    # No flag on the day: the longest wins, whatever the order.
    assert mains([sleep_point('p', *nap), sleep_point('n', *night)]) == {'p': False, 'n': True}
    assert mains([sleep_point('n', *night), sleep_point('p', *nap)]) == {'n': True, 'p': False}
    # Only explicit false flags: no main sleep that day.
    assert mains([sleep_point('n', *night, main=False), sleep_point('p', *nap, main=False)]) == {'n': False, 'p': False}


def test_unreadable_or_unsucceeded_stages_give_no_hypnogram_but_keep_the_summary():
    start, end = lm('2026-09-10'), lm('2026-09-10') + 3600
    point = sleep_point('a', start, end, stages=[('LIGHT', start, start + 600), ('CORE', start + 600, end)])
    sessions, segments = map_sleep([point], TZ)
    assert segments == [] and sessions[0]['asleep_min'] is not None
    point = sleep_point('b', start, end, stages=[('LIGHT', start, end)])
    point['sleep']['metadata']['stagesStatus'] = 'FAILED'
    assert map_sleep([point], TZ)[1] == []


def test_exercises_map_to_their_local_start_day_with_our_columns():
    start = lm('2026-09-10') + 6 * 3600
    (e,) = map_exercises([exercise_point('ex/1', start, start + 1800)], TZ)
    assert (e['id'], e['day'], e['exercise_type'], e['name'], e['calories'], e['distance_m']) == (
        'ex/1', '2026-09-10', 'RUNNING', 'Run', 300.5, 5000)
    assert (e['active_duration_s'], e['start_offset_min'], e['source']) == (1740, 330, 'FITBIT')
    assert map_exercises([exercise_point('ex/2', start, start - 1)], TZ) == []


def test_hrv_and_activity_levels():
    t = lm('2026-09-10')
    assert map_hrv([hrv_point(t, '35.5'), hrv_point(t + 300, -1), {'heartRateVariability': {}}], TZ) == {
        t: {'ts': t, 'rmssd_ms': 35.5, 'utc_offset_min': 330, 'raw': hrv_point(t, '35.5')}}
    levels = map_activity_levels([level_point(t, t + 60, 'VERY_ACTIVE'), level_point(t + 60, t + 60),
                                  level_point(t + 120, t + 180, 'UNKNOWN')], TZ)
    assert levels == [{'start_at': t, 'end_at': t + 60, 'level': 'very_active', 'utc_offset_min': 330}]


def test_extras_records_and_height():
    points = [rollup_point('distance', '2026-09-10', millimetersSum='5000000'), rollup_point('distance', '2026-09-11')]
    assert map_extra('distance', points) == [{'day': '2026-09-10', 'key': 'distance', 'value': 5}]
    am = rollup_point('activeMinutes', '2026-09-10', activeMinutesRollupByActivityLevel=[
        {'activityLevel': 'LIGHT', 'activeMinutesSum': '30'}, {'activityLevel': 'VIGOROUS', 'activeMinutesSum': '10'}])
    assert map_extra('active-minutes', [am]) == [{'day': '2026-09-10', 'key': 'active_minutes', 'value': 10},
                                                 {'day': '2026-09-10', 'key': 'light_minutes', 'value': 30}]
    t = lm('2026-09-10')
    assert map_height([{'height': {'sampleTime': {'physicalTime': iso(t)}, 'heightMillimeters': '1755'}}]) == {
        'ts': t, 'cm': 175.5}
    ecg = {'name': 'ecg/1', 'electrocardiogram': {'interval': {'startTime': iso(t)}, 'resultClassification': 'NORMAL',
                                                  'beatsPerMinuteAvg': '64.4', 'waveform': [1, 2, 3]}}
    assert map_records('electrocardiogram', [ecg], TZ) == [
        {'id': 'ecg/1', 'kind': 'ecg', 'ts': t, 'day': '2026-09-10', 'data': {'result': 'NORMAL', 'avgBpm': 64}}]
