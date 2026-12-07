"""Assemble Strain inputs, calculate days, and serialize cardio strain."""
import asyncio
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
import time

import demo_athlete
from health_reader import _local_datetime
from models import StrainResponse
from provider_payload import payload_boundary
from strain import StrainConfig, calculate_strain, day_window, strain_analytics


_daily_cache = OrderedDict()


def _encode_day(value):
    if isinstance(value, datetime):
        return {'_datetime': value.isoformat()}
    if isinstance(value, date):
        return {'_date': value.isoformat()}
    raise TypeError(type(value).__name__)


def _decode_day(value):
    if set(value) == {'_datetime'}:
        return datetime.fromisoformat(value['_datetime'])
    if set(value) == {'_date'}:
        return date.fromisoformat(value['_date'])
    return value


async def load_strain_days(client, start, end, now, age, config=StrainConfig()):
    """(values by day, sessions) for start..end. Connected (Postgres) clients use strain_days: finalized past days
    are read, never recomputed. Other readers (in-memory fixtures) compute every day from their inputs."""
    if getattr(client, 'backend', None) == 'postgres':
        from strain_days import load_strain_days as load_postgres
        return await load_postgres(client, start, end, now, age, config)
    inputs = await fetch_strain_inputs(client, start, end)
    values = calculate_days(start, end, now, getattr(client, 'strain_timezone', timezone.utc), age,
                            getattr(client, 'strain_sex', 'm'), getattr(client, 'strain_sex_defaulted', True),
                            inputs, config, getattr(client, 'account_key', None), getattr(client, 'strain_hr_max', None))
    return values, inputs[1]


@payload_boundary
def sleep_windows(points: list[dict]) -> list[dict]:
    sleeps = {}
    for point in points:
        sleep = point.get('sleep', {})
        interval = sleep.get('interval', {})
        if not interval.get('startTime') or not interval.get('endTime'):
            continue
        start = _local_datetime(interval['startTime'], interval.get('startUtcOffset', '0s'), preserve_offset=True)
        end = _local_datetime(interval['endTime'], interval.get('endUtcOffset', '0s'), preserve_offset=True)
        if end <= start:
            continue
        metadata = sleep.get('metadata', {})
        sleeps[(start, end)] = {'start': start, 'end': end, 'nap': metadata.get('nap', False),
                                'main_sleep': metadata.get('mainSleep')}
    return list(sleeps.values())


async def fetch_strain_inputs(client, start: date, end: date):
    # Extra dates cover sleeps and activities spanning midnight, plus 7 RHR nights.
    samples, sessions, points, health = await asyncio.gather(
        client.get_intraday_heart_rate(start - timedelta(days=2), end + timedelta(days=1), preserve_offset=True),
        client.get_workout_sessions(start - timedelta(days=2), end + timedelta(days=1), preserve_offset=True),
        client.get_sleep_stage_points(start - timedelta(days=2), end + timedelta(days=2)),
        client.get_health_history(start - timedelta(days=6), end, ('rhr',)),
    )
    rhrs = {date.fromisoformat(item['date']): item['value'] for item in health.get('rhr', [])}
    return samples, sessions, sleep_windows(points), rhrs


def calculate_days(start: date, end: date, now: datetime, tz, age, sex, sex_defaulted,
                   inputs, config=StrainConfig(), account=None, hr_max=None):
    samples, sessions, sleeps, rhrs = inputs
    timestamps = None
    results = {}
    day = start
    while day <= end:
        key = (account, day, str(tz), age, sex, sex_defaulted, config, hr_max)
        cached = _daily_cache.get(key) if account else None
        if cached and cached[0] > time.monotonic():
            results[day] = cached[1]
            _daily_cache.move_to_end(key)
        else:
            if timestamps is None:
                samples = sorted(samples, key=lambda item: item[0].astimezone(timezone.utc))
                timestamps = [stamp.astimezone(timezone.utc) for stamp, _ in samples]
            window = day_window(day, now, sleeps, tz, config)
            rest = [rhrs[day - timedelta(days=i)] for i in range(6, -1, -1) if day - timedelta(days=i) in rhrs]
            left = bisect_left(timestamps, window['start'].astimezone(timezone.utc))
            right = bisect_right(timestamps, window['end'].astimezone(timezone.utc))
            value = calculate_strain(samples[left:right], sessions, window, age, rest, sex, sex_defaulted, config, hr_max)
            value.update(date=day, day_window=window)
            results[day] = value
            if account:
                expiry = 60 if day == now.astimezone(tz).date() else 6 * 3600
                _daily_cache[key] = (time.monotonic() + expiry, value)
                while len(_daily_cache) > 4096:
                    _daily_cache.popitem(last=False)
        day += timedelta(days=1)
    return results


def strain_response(current, history, mode, age, recovery=None, config=StrainConfig()):
    def rounded(value, places=1):
        return round(value, places) if value is not None else None
    score = current['strain']
    response = StrainResponse(
        date=current['date'].isoformat(), mode=mode, day_window=current['day_window'],
        strain=rounded(score), label=current['label'], load=rounded(current['load']),
        coverage=current['coverage'], low_coverage=current['low_coverage'], calibrating=current['calibrating'],
        age_missing=current['age_missing'], params=current['params'],
        analytics=strain_analytics(list(history.values()), current['date'], score, recovery, config),
        suggested_workouts=[{**w, 'avg_hr': rounded(w['avg_hr'])} for w in current['suggested_workouts']],
        score_21=rounded(score), score_100=rounded(score / 21 * 100) if score is not None else None,
        workout_strain=rounded(current['workout_load']), incidental_strain=rounded(current['incidental_load']),
        zone_minutes=current['zone_minutes'], activity_zone_minutes=current['activity_zone_minutes'],
        workouts=[{**w, 'strain': rounded(w['strain']), 'load': rounded(w['load']), 'avg_hr': rounded(w['avg_hr'])} for w in current['workouts']],
        avg_hr=rounded(current['avg_hr']), max_hr=current['max_hr'], age_used=age,
        age_is_default=current['age_missing'], is_calibrating=current['calibrating'], is_mock=mode == 'demo',
        sample_count=current['sample_count'], counted_minutes=current['counted_minutes'],
        # Days saved before this field existed have no sustained peak.
        peak_hr_sustained=rounded(current.get('peak_hr_sustained')), hr_max_exceeded=current.get('hr_max_exceeded', False),
    )
    response._raw_strain = score
    for workout, raw in zip(response.workouts, current['workouts']):
        workout._raw_strain = raw['strain']
    return response


def demo_inputs(start: date, end: date, tz):
    """Replay the demo athlete's raw readings, never preset scores or load values."""
    samples, sessions, sleeps, rhrs, steps = [], [], [], {}, {}
    day = start - timedelta(days=7)
    while day <= end + timedelta(days=1):
        wake = datetime.combine(day, datetime.min.time(), tzinfo=tz) + timedelta(hours=demo_athlete.WAKE_HOUR)
        sleeps.append({'start': wake - timedelta(hours=8), 'end': wake, 'main_sleep': True})
        morning = demo_athlete.vitals(day)
        if morning:
            rhrs[day] = round(morning['rhr'])
        day_samples, logged, steps[day] = demo_athlete.day_samples(day, tz)
        samples += day_samples
        sessions += logged
        day += timedelta(days=1)
    return (samples, sessions, sleeps, rhrs), steps
