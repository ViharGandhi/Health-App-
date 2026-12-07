"""App Stress Monitor: pulse's HR-only Stress Monitor, presented in the app's /api/stress shape.

The algorithm is pulse's (src/core/algorithms/stress.ts; pulse_scoring.stress): each still, awake minute's mean
HR is z-scored against a personal daytime baseline folded over earlier days and mapped onto 0-3. Minutes near
steps, workouts and sleep are not scored. Per-day results come from pulse_days (finalized once, today live).

Mapping into the existing response (pulse has no equivalent for the HRV fields or a sleep-time stress):
- minutes / average / latest come from pulse's lowMin, mediumMin, highMin, average and latest (minute ends);
- each scored minute is one point; unscored minutes are merged into runs, labelled (in the previous model's
  states) sleep, workout or movement near steps (ACTIVE), missing HR (GAP), or baseline building (no reference
  HR yet);
- the reference is built from earlier days only (baseline_leaks is always false); low_confidence = pulse's
  provisional (the fallback sigma while the baseline is not usable); baseline_days = valid prior days folded;
- sleep_stress is None (pulse does not score sleep); non_activity_stress is the day average;
- HRV fields are zero / false: the model is HR-only;
- a latest reading older than 15 minutes is withheld as stale on today only (a past day ends at midnight);
- per-minute points are returned for the shown (`current`) day only; trend days carry their totals.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, time, timedelta, timezone

import pulse_days

MODEL = 'pulse-daytime-hr-v1'
STALE_MINUTES = 15
DEMO_CUTOFF = time(14, 45)
DEMO_HISTORY_DAYS = 41
LIMITATIONS = ('Independent, unvalidated wellness estimate (ported from pulse). Still, awake minutes are scored '
               'from heart rate against your daytime resting baseline from earlier days; sleep, workouts, minutes '
               'near steps and missing heart rate stay unscored. Not WHOOP or Bevel.')


def category(score):
    return 'low' if score < 1 else 'medium' if score < 2 else 'high'


def _inside(intervals, ts):
    return any(a <= ts < b for a, b in intervals)


def day_points(d: pulse_days.Day, end: float, tz, sleeps, workouts) -> list[dict]:
    """One point per scored minute and one per run of unscored minutes, up to `end`."""
    if not d.hr_count or d.minute_hr is None or d.stress_minutes is None:
        return []
    n = min(len(d.minute_hr), max(0, math.ceil((end - d.start) / 60)))
    reference = d.stress.get('reference_hr')
    points = []
    for m in range(n):
        left = d.start + m * 60
        right = min(left + 60, end)
        score, hr = d.stress_minutes[m], d.minute_hr[m]
        if score is not None:
            points.append({'start': left, 'end': right, 'score': score, 'state': 'STILL', 'reason': None,
                           'source': 'hr_only', 'hr': hr})
            continue
        middle = left + 30
        # The previous model's states (STILL / ACTIVE / SLEEP / GAP); pulse only says "not scored".
        state, reason = (('SLEEP', None) if _inside(sleeps, middle) else
                         ('ACTIVE', 'exercise_recovery') if _inside(workouts, middle) else
                         ('GAP', 'missing_hr') if hr is None else
                         ('STILL', 'baseline_building') if reference is None else ('ACTIVE', 'exercise_recovery'))
        last = points[-1] if points else None
        if last and last['score'] is None and (last['state'], last['reason']) == (state, reason) and last['end'] == left:
            last['end'] = right
        else:
            points.append({'start': left, 'end': right, 'score': None, 'state': state, 'reason': reason,
                           'source': 'unavailable', 'hr': None})
    for p in points:
        p['start'], p['end'] = datetime.fromtimestamp(p['start'], tz), datetime.fromtimestamp(p['end'], tz)
        if p['hr'] is not None:
            p['hr'] = round(float(p['hr']), 1)
    return points


def present_day(d: pulse_days.Day, tz, now: float, overlays: list[dict], *, points: bool, demo: bool) -> dict:
    start, calendar_end = d.start, d.end
    end = max(start, min(calendar_end, now))
    row = d.stress or {}
    minutes = {'low': float(row.get('low_min', 0)), 'medium': float(row.get('medium_min', 0)),
               'high': float(row.get('high_min', 0))}
    scored = sum(minutes.values())
    elapsed = (end - start) / 60
    latest = row.get('latest')
    latest_end = latest['ts'] + 60 if latest else None
    sleeps = [(o['start'].timestamp(), o['end'].timestamp()) for o in overlays if o['kind'] == 'sleep']
    workouts = [(o['start'].timestamp(), o['end'].timestamp()) for o in overlays if o['kind'] == 'activity']
    day_overlays = []
    for o in overlays:
        left, right = max(start, o['start'].timestamp()), min(end, o['end'].timestamp())
        if right > left:
            day_overlays.append({**o, 'start': datetime.fromtimestamp(left, tz), 'end': datetime.fromtimestamp(right, tz)})
    # Staleness only means something while the day is running.
    stale = bool(latest and end < calendar_end and end - latest_end > STALE_MINUTES * 60)
    masked = bool(latest and end < calendar_end and _inside(workouts, end - 1))
    shown = latest is not None and not stale and not masked
    status = ('synthetic' if demo else 'estimated' if scored else
              'baseline_building' if d.hr_count and row.get('reference_hr') is None else 'no_hr')
    average = row.get('average')
    return {'date': d.day.isoformat(), 'start': datetime.fromtimestamp(start, tz), 'end': datetime.fromtimestamp(end, tz),
            'calendar_end': datetime.fromtimestamp(calendar_end, tz),
            'average': round(average, 2) if average is not None else None, 'minutes': minutes,
            'unscored_minutes': elapsed - scored, 'scored_minutes': scored, 'elapsed_minutes': elapsed,
            'coverage': scored / elapsed if elapsed else 0,
            'points': day_points(d, end, tz, sleeps, workouts) if points else [], 'overlays': day_overlays,
            'latest_score': round(latest['value'], 1) if shown else None,
            'latest_level': category(latest['value']) if shown else None,
            'latest_at': datetime.fromtimestamp(latest_end, tz) if latest else None, 'stale': stale,
            'hrv_samples': 0, 'awake_hrv_samples': 0, 'status': status,
            'baseline_days': int(row.get('baseline_days', 0)), 'baseline_mode': row.get('baseline_status', 'calibrating'),
            'baseline_leaks': False, 'low_confidence': bool(row.get('provisional', True)),
            'hrv_quality_verified': False, 'hrv_quality_rejected': 0, 'sleep_hrv_enabled': False,
            'night_context_enabled': False, 'sleep_stress': None,
            'non_activity_stress': round(average, 2) if average is not None else None,
            # pulse's own outputs, beyond the app's shape.
            'reference_hr': row.get('reference_hr'), 'longest_high': _longest(row.get('longest_high'), tz),
            'hourly': row.get('hourly', [])}


def _longest(value, tz):
    return value and {'start': datetime.fromtimestamp(value['start'], tz), 'minutes': value['minutes']}


def _overlays(sleep_points, workouts) -> list[dict]:
    out = []
    for point in sleep_points:
        sleep = point.get('sleep', {})
        interval = sleep.get('interval', {})
        if not interval.get('startTime') or not interval.get('endTime') or sleep.get('metadata', {}).get('processed') is False:
            continue
        out.append({'kind': 'sleep', 'name': 'Sleep',
                    'start': datetime.fromisoformat(interval['startTime'].replace('Z', '+00:00')),
                    'end': datetime.fromisoformat(interval['endTime'].replace('Z', '+00:00'))})
    out += [{'kind': 'activity', 'name': w['activity_name'], 'start': w['start'], 'end': w['end']}
            for w in workouts if w['end'] > w['start']]
    return sorted(out, key=lambda o: o['start'])


def demo_days(first, last, tz, now: float):
    """Synthetic minute HR, steps during workouts, sleep and workouts (as the previous demo), scored in memory."""
    from activity_details import showcase_inputs
    from mock_sleep_stage_ranges import mock_stage_points
    _, sessions, _, _ = showcase_inputs(first, last, tz)[0]
    sleep_points = [p for i in range((last - first).days + 2) for p in mock_stage_points(first + timedelta(days=i), 1)]
    sleeps = [(datetime.fromisoformat(p['sleep']['interval']['startTime'].replace('Z', '+00:00')).timestamp(),
               datetime.fromisoformat(p['sleep']['interval']['endTime'].replace('Z', '+00:00')).timestamp()) for p in sleep_points]
    workouts = [(s['start'].timestamp(), s['end'].timestamp(), s['activity_name']) for s in sessions]
    hr, steps = [], {}
    start = datetime.combine(first, time.min, tzinfo=tz).timestamp()
    for ts in range(int(start), int(now), 60):
        local = datetime.fromtimestamp(ts, tz)
        if 660 <= local.hour * 60 + local.minute < 780:
            continue  # a synthetic off-wrist gap at 11:00-13:00 each day
        bpm = 70 + 5 * math.sin(ts / 3700) + 2 * math.sin(ts / 19)
        if _inside(sleeps, ts):
            bpm = 56 + 3 * math.sin(ts / 190)
        for a, b, name in workouts:
            if a <= ts < b:
                bpm = (105 if 'walk' in name.lower() else 170 if 'run' in name.lower() else 125) + 5 * math.sin(ts / 35)
                if 'walk' in name.lower() or 'run' in name.lower():
                    steps[ts] = 100
        hr.append((ts, bpm))
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    by_day = {}
    for p, interval in zip(sleep_points, sleeps):
        wake = datetime.fromisoformat(p['sleep']['interval']['endTime'].replace('Z', '+00:00')).astimezone(tz).date()
        by_day.setdefault(wake, []).append(interval)
    computed = pulse_days.compute_in_memory(days, tz, hr, steps, [(a, b) for a, b in sleeps] + [(a, b) for a, b, _ in workouts], by_day)
    return computed, _overlays(sleep_points, sessions)


async def stress_monitor(client, end_day, tz, *, days=7, now=None, demo=False, age=None):
    first = end_day - timedelta(days=days - 1)
    if demo:
        now_ts = datetime.combine(end_day, DEMO_CUTOFF, tzinfo=tz).timestamp()
        # Synthetic history from a fixed start (two weeks before the longest window), so the baseline is usable
        # and a day scores the same in the 7- and 28-day views.
        computed, overlays = demo_days(end_day - timedelta(days=DEMO_HISTORY_DAYS), end_day, tz, now_ts)
    else:
        now_ts = (now or datetime.now(timezone.utc)).timestamp()
        computed = await pulse_days.load(client, tz, end_day, now_ts, minutes_for=[end_day])
        sleep_points, workouts = await _context(client, first, end_day)
        overlays = _overlays(sleep_points, workouts)
    history = []
    for i in range(days):
        day = first + timedelta(days=i)
        d = computed.get(day) or pulse_days.Day(day, *pulse_days.bounds(day, tz))
        history.append(present_day(d, tz, now_ts, overlays, points=day == end_day, demo=demo))
    return {'is_mock': demo, 'model': MODEL, 'validated': False, 'timezone': str(tz), 'current': history[-1],
            'days': history, 'data_source': 'synthetic' if demo else 'stored_google_health', 'limitations': LIMITATIONS}


async def _context(client, first, last):
    return await asyncio.gather(client.get_sleep_stage_points(first - timedelta(days=1), last + timedelta(days=1)),
                                client.get_workout_sessions(first - timedelta(days=1), last, preserve_offset=True))
