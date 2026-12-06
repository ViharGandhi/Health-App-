"""Pure mappers: Google Health API v4 data points -> rows for the normalized tables. No I/O.

Ported from pulse src/server/sources/google/map.ts (https://github.com/adityaongit/pulse,
PolyForm Noncommercial 1.0.0). Pulse's note: "Shapes from Hælan's probe/findings/field-map.md and
its api/map*.ts (AGPL-3.0); see docs/data-notes.md. Unconfirmed on the Fitbit Air."

int64 fields arrive as JSON strings, and proto3 omits zero, false and empty fields, so every read goes
through num/str_ and treats "absent" as "unknown", never as zero.

Rows use our 0001 column names. Instants stay unix seconds and days `YYYY-MM-DD` strings here; the
writer adapts them to timestamptz/date. pulse's logged-entry mappers (Journal › Log) are not ported.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sync.time import js_round, local_day, utc_offset_s

Obj = dict


def is_obj(v: Any) -> bool:
    return isinstance(v, dict)


def at(v: Any, path: str) -> Any:
    """Own-key path lookup."""
    for k in path.split('.'):
        if not isinstance(v, dict) or k not in v:
            return None
        v = v[k]
    return v


def num(v: Any) -> Optional[float]:
    """A number, or an int64 sent as a string. Booleans are not numbers (JS `typeof true` is "boolean")."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        n = float(v)
    elif isinstance(v, str) and v.strip() != '':
        try:
            n = float(v.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(n):
        return None
    return int(n) if n.is_integer() else n


def int_(v: Any) -> Optional[int]:
    n = num(v)
    return None if n is None else js_round(n)


def str_(v: Any) -> Optional[str]:
    return v if isinstance(v, str) and v != '' else None


def per(v: Optional[float], d: float) -> Optional[float]:
    return None if v is None else v / d


_RFC3339 = re.compile(r'(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}(?::\d{2})?)(?:\.(\d+))?([Zz]|[+-]\d{2}:?\d{2})?')


def secs(v: Any) -> Optional[int]:
    """Unix seconds of an RFC 3339 instant (Date.parse, floored)."""
    if not isinstance(v, str):
        return None
    m = _RFC3339.fullmatch(v.strip())
    if not m:
        return None
    day, clock, frac, zone = m.groups()
    text = f'{day}T{clock}' + (f'.{frac[:6]}' if frac else '')
    if zone in (None, 'Z', 'z'):
        text += '+00:00'
    else:
        text += zone if ':' in zone else f'{zone[:3]}:{zone[3:]}'
    try:
        return math.floor(datetime.fromisoformat(text).timestamp())
    except ValueError:
        return None


def civil(v: Any) -> Optional[str]:
    """`YYYY-MM-DD` from a civil `{year, month, day}` (numbers, or numeric strings)."""
    y, m, d = (num(at(v, k)) for k in ('year', 'month', 'day'))
    if y is None or m is None or d is None:
        return None
    return f'{y}-{str(m).zfill(2)}-{str(d).zfill(2)}'


def body_key(type_id: str) -> str:
    """The body key of a type: `daily-resting-heart-rate` -> `dailyRestingHeartRate`."""
    return re.sub(r'-(\w)', lambda m: m.group(1).upper(), type_id)


def platform(p: Any) -> Optional[str]:
    return str_(at(p, 'dataSource.platform'))


def duration_s(v: Any) -> Optional[float]:
    """Seconds from a proto Duration ("3600s", "1.5s")."""
    if isinstance(v, str) and re.fullmatch(r'-?\d+(\.\d+)?s', v):
        n = float(v[:-1])
        return int(n) if n.is_integer() else n
    return None


def total(*xs: Optional[float]) -> Optional[float]:
    """pulse's `sum`: None when every part is missing, else the sum with missing parts as 0."""
    if all(x is None for x in xs):
        return None
    return sum(x or 0 for x in xs)


def as_list(v: Any) -> list:
    return v if isinstance(v, list) else []


def offset_min(v: Any, ts: Optional[int], tz: str) -> int:
    """Ojas addition: a point's own UTC offset (a proto Duration) in minutes, else the zone's at `ts`.
    0001 keeps every sample's and session's offset, which our calculators read."""
    s = duration_s(v)
    if s is not None:
        return js_round(s / 60)
    return utc_offset_s(ts, tz) // 60 if ts is not None else 0


# --- Daily rows -------------------------------------------------------------------------------------

def _hr_zones(v: Any) -> Optional[list[int]]:
    """`heartRateZones[]` -> `[light, moderate, vigorous, peak]` minimum bpm, then the peak maximum. None unless all
    four zones are there with increasing minimums and a peak maximum above the peak minimum."""
    def zone(t: str):
        return next((z for z in as_list(v) if at(z, 'heartRateZoneType') == t), None)
    bounds = [int_(at(zone(t), 'minBeatsPerMinute')) for t in ZONE_TYPES] + [int_(at(zone('PEAK'), 'maxBeatsPerMinute'))]
    for i, b in enumerate(bounds):
        if b is None or b <= 0 or (i > 0 and b <= bounds[i - 1]):
            return None
    return bounds


# Google's zone order; Pulse's zones 1-4 are these.
ZONE_TYPES = ['LIGHT', 'MODERATE', 'VIGOROUS', 'PEAK']

# Payload object -> daily_metrics columns, per list type. Civil-date types keep Google's day as-is.
DAILY: dict[str, Callable[[Obj], dict]] = {
    # The average is what Recovery's baseline uses; the deep-sleep RMSSD is stored beside it, never mixed in.
    'daily-heart-rate-variability': lambda o: {
        'hrv_ms': num(o.get('averageHeartRateVariabilityMilliseconds')),
        'hrv_deep_ms': num(o.get('deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds')),
    },
    # pulse's rhr_bpm is our google_rhr_bpm: display only, never a scoring input (Recovery uses sleep_rhr).
    'daily-resting-heart-rate': lambda o: {
        'google_rhr_bpm': num(o.get('beatsPerMinute')),
        'rhr_method': str_(at(o, 'dailyRestingHeartRateMetadata.calculationMethod')),
    },
    'daily-respiratory-rate': lambda o: {'resp_bpm': num(o.get('breathsPerMinute'))},
    # The deviation is nightly − Google's baseline (a 30-night median); its SD sets Health Monitor's range.
    'daily-sleep-temperature-derivations': lambda o: {
        'nightly_temp_c': num(o.get('nightlyTemperatureCelsius')),
        'temp_baseline_c': num(o.get('baselineTemperatureCelsius')),
        'temp_sd_c': num(o.get('relativeNightlyStddev30dCelsius')),
    },
    'daily-heart-rate-zones': lambda o: {'hr_zones': _hr_zones(o.get('heartRateZones'))},
    'daily-oxygen-saturation': lambda o: {'spo2_pct': num(o.get('averagePercentage'))},
    'daily-vo2-max': lambda o: {'vo2max_daily': num(o.get('vo2Max'))},
    # Sample types: the latest reading of the local day.
    'run-vo2-max': lambda o: {'vo2max_run': num(o.get('runVo2Max'))},
    'weight': lambda o: {'weight_kg': per(num(o.get('weightGrams')), 1000)},
    'body-fat': lambda o: {'body_fat_pct': num(o.get('percentage'))},
}
DAILY_TYPES = list(DAILY)


def map_daily(type_id: str, points: list, tz: str) -> list[dict]:
    """One row per local day. A `date` type uses its civil date; a sample type its sample's local day, latest wins."""
    key = body_key(type_id)
    by_day: dict[str, tuple[int, dict]] = {}
    for p in points:
        o = at(p, key)
        if not is_obj(o):
            continue
        t = secs(at(o, 'sampleTime.physicalTime'))
        day = civil(o.get('date')) or (None if t is None else local_day(t, tz))
        if not day:
            continue
        prev = by_day.get(day)
        if prev is None or (t or 0) >= prev[0]:
            by_day[day] = (t or 0, {'day': day, **DAILY[type_id](o)})
    return [row for _, row in by_day.values()]


def _range(low: Optional[float], high: Optional[float]):
    """Both ends when both are there and low < high; else neither."""
    return (low, high) if low is not None and high is not None and low < high else (None, None)


def _time_in_zones(o: Obj) -> dict:
    # LIGHT + MODERATE and VIGOROUS + PEAK, Pulse Age's two activity terms. A zone the day lacks counts as 0;
    # a point with no zones at all is skipped.
    zones = as_list(o.get('timeInHeartRateZones'))

    def minutes(*types: str):
        if not zones:
            return None
        parts = [duration_s(at(z, 'duration')) for z in zones if str(at(z, 'heartRateZone')) in types]
        return per(total(0, *parts), 60)
    return {'light_moderate_min': minutes('LIGHT', 'MODERATE'), 'vigorous_peak_min': minutes('VIGOROUS', 'PEAK')}


def _rhr_range(o: Obj) -> dict:
    low, high = _range(num(o.get('beatsPerMinuteMin')), num(o.get('beatsPerMinuteMax')))
    return {'rhr_range_low': low, 'rhr_range_high': high}


def _hrv_range(o: Obj) -> dict:
    low, high = _range(num(o.get('averageHeartRateVariabilityMillisecondsMin')),
                       num(o.get('averageHeartRateVariabilityMillisecondsMax')))
    return {'hrv_range_low': low, 'hrv_range_high': high}


# `dailyRollUp` points -> daily totals. Google merges sources server-side and omits days with no data.
ROLLUP: dict[str, Callable[[Obj], dict]] = {
    # Value path unobserved (Hælan saw floors.countSum, an int64 string); confirm on Fitbit Air.
    'steps': lambda o: {'steps': int_(o.get('countSum'))},
    'total-calories': lambda o: {'calories': num(o.get('kcalSum'))},
    'time-in-heart-rate-zone': _time_in_zones,
    # Personal ranges: a dailyRollUp on the daily type answers with a differently named value (ROLLUP_KEY).
    'daily-resting-heart-rate': _rhr_range,
    'daily-heart-rate-variability': _hrv_range,
}

# The roll-up value's key where it is not the type's camelCase.
ROLLUP_KEY = {
    'daily-resting-heart-rate': 'restingHeartRatePersonalRange',
    'daily-heart-rate-variability': 'heartRateVariabilityPersonalRange',
}


def map_rollup(type_id: str, points: list) -> list[dict]:
    """Points whose value is missing are skipped, so a renamed value path writes nothing rather than nulls."""
    out = []
    for p in points:
        day = civil(at(p, 'civilStartTime.date'))
        o = at(p, ROLLUP_KEY.get(type_id) or body_key(type_id))
        if not day or not is_obj(o):
            continue
        values = ROLLUP[type_id](o)
        if all(v is None for v in values.values()):
            continue
        out.append({'day': day, **values})
    return out


# --- Intraday ---------------------------------------------------------------------------------------

def map_heart_rate(points: list, tz: str = 'UTC') -> dict[int, tuple[int, int]]:
    """Band heart rate, unix second -> (bpm, UTC offset minutes). HEALTH_CONNECT carries phone and third-party apps,
    so it is dropped: hr_days is the band's alone. A repeated second keeps the last point.
    Ojas addition: the sample's UTC offset is kept beside the bpm (0001 hr_days.utc_offset_min)."""
    out: dict[int, tuple[int, int]] = {}
    for p in points:
        if platform(p) == 'HEALTH_CONNECT':
            continue
        ts = secs(at(p, 'heartRate.sampleTime.physicalTime'))
        bpm = int_(at(p, 'heartRate.beatsPerMinute'))
        if ts is not None and bpm is not None and bpm > 0:
            out[ts] = (bpm, offset_min(at(p, 'heartRate.sampleTime.utcOffset'), ts, tz))
    return out


def map_steps_minutes(points: list) -> dict[int, int]:
    """Steps per minute (minute-start unix second -> count), the maximum across sources: summing would
    double-count a walk both the band and the phone saw. An interval longer than a minute is spread evenly
    over the minutes it touches."""
    by_source: dict[str, dict[int, int]] = {}
    for p in points:
        start = secs(at(p, 'steps.interval.startTime'))
        end = secs(at(p, 'steps.interval.endTime'))
        n = int_(at(p, 'steps.count'))
        if start is None or end is None or n is None or n <= 0 or end < start:
            continue
        source = '|'.join('' if x is None else str(x) for x in (
            platform(p), at(p, 'dataSource.device.displayName'), at(p, 'dataSource.application.packageName')))
        mine = by_source.setdefault(source, {})
        first = start // 60
        minutes = max(1, -(-end // 60) - first)
        for i in range(minutes):
            share = (n * (i + 1)) // minutes - (n * i) // minutes
            ts = (first + i) * 60
            mine[ts] = mine.get(ts, 0) + share
    out: dict[int, int] = {}
    for mine in by_source.values():
        for ts, n in mine.items():
            out[ts] = max(out.get(ts, 0), n)
    return out


# --- Sessions ---------------------------------------------------------------------------------------

# noop's lowercase stage vocabulary.
STAGES = {'AWAKE': 'awake', 'LIGHT': 'light', 'DEEP': 'deep', 'REM': 'rem'}


def point_id(p: Any, kind: str, start: int) -> str:
    """A point's stable id: its resource name, which survives a re-fetch, else type and start."""
    return str_(at(p, 'name')) or f'{kind}-{start}'


def _duration(s: dict) -> int:
    return s['end_at'] - s['start_at']


def _longest(xs: list[dict]) -> dict:
    """Longest first, then earliest, then id: deterministic whatever order the API returned."""
    return sorted(xs, key=lambda s: (-_duration(s), s['start_at'], s['id']))[0]


def map_sleep(points: list, tz: str) -> tuple[list[dict], list[dict]]:
    """Sleep sessions, each on its local wake day, and their stage segments.

    `is_main`: one session per wake day at most. Sessions flagged `metadata.mainSleep` win, even when
    shorter. A day where no session carries the flag at all falls back to its longest session. proto3
    omits `false`, so a nap next to a flagged night reads as unflagged and loses; a day whose only
    flags are an explicit `false` has no main sleep.

    Segments only for `stagesStatus` SUCCEEDED with a recognised stage list; any other session keeps
    its summary minutes and gets no hypnogram.
    """
    sessions: dict[str, tuple[dict, Any]] = {}
    segments: dict[str, list[dict]] = {}
    for p in points:
        o = at(p, 'sleep')
        start = secs(at(o, 'interval.startTime'))
        end = secs(at(o, 'interval.endTime'))
        if not is_obj(o) or start is None or end is None or end <= start:
            continue
        sid = point_id(p, 'sleep', start)
        stages_status = str_(at(o, 'metadata.stagesStatus'))
        summary = at(o, 'summary.stagesSummary')

        def stage_summary(type_: str):
            return next((x for x in summary if at(x, 'type') == type_), None) if isinstance(summary, list) else None

        def minutes_in(type_: str):
            s = stage_summary(type_)
            return None if s is None else int_(at(s, 'minutes'))

        def count_in(type_: str):
            s = stage_summary(type_)
            return None if s is None else int_(at(s, 'count'))

        sessions[sid] = ({
            'id': sid,
            'day': local_day(end, tz),
            'start_at': start,
            'end_at': end,
            'is_main': False,
            'processed': at(o, 'metadata.processed') is True,
            'stages_status': stages_status,
            'asleep_min': int_(at(o, 'summary.minutesAsleep')),
            'awake_min': int_(at(o, 'summary.minutesAwake')),
            'deep_min': minutes_in('DEEP'),
            'light_min': minutes_in('LIGHT'),
            'rem_min': minutes_in('REM'),
            'source': platform(p) or 'google',
            # Ojas addition: offsets, nap flag, type, summary minutes, stage counts and the raw point,
            # which our sleep calculators and the sleep resting-HR calculation read.
            'start_offset_min': offset_min(at(o, 'interval.startUtcOffset'), start, tz),
            'end_offset_min': offset_min(at(o, 'interval.endUtcOffset'), end, tz),
            'is_nap': at(o, 'metadata.nap') is True,
            'type': str_(o.get('type')),
            'period_min': int_(at(o, 'summary.minutesInSleepPeriod')),
            'latency_min': int_(at(o, 'summary.minutesToFallAsleep')),
            'after_wake_min': int_(at(o, 'summary.minutesAfterWakeUp')),
            'deep_count': count_in('DEEP'),
            'light_count': count_in('LIGHT'),
            'rem_count': count_in('REM'),
            'awake_count': count_in('AWAKE'),
            'raw': p,
        }, at(o, 'metadata.mainSleep'))

        stages = at(o, 'stages')
        segs: dict[int, dict] = {}  # by start: the segment key
        if stages_status == 'SUCCEEDED' and isinstance(stages, list):
            for s in stages:
                s_start = secs(at(s, 'startTime'))
                s_end = secs(at(s, 'endTime'))
                stage = STAGES.get(str(at(s, 'type')))
                if not stage or s_start is None or s_end is None:
                    segs.clear()  # a stage we can't read makes the whole hypnogram suspect
                    break
                if s_end > s_start:
                    segs[s_start] = {'session_id': sid, 'start_at': s_start, 'end_at': s_end, 'stage': stage}
        segments[sid] = sorted(segs.values(), key=lambda x: x['start_at'])

    by_day: dict[str, list[tuple[dict, Any]]] = {}
    for s in sessions.values():
        by_day.setdefault(s[0]['day'], []).append(s)
    for day in by_day.values():
        flagged = [row for row, flag in day if flag is True]
        unflagged = all(not isinstance(flag, bool) for _, flag in day)
        main = _longest(flagged) if flagged else (_longest([row for row, _ in day]) if unflagged else None)
        if main is not None:
            main['is_main'] = True
    return [row for row, _ in sessions.values()], [seg for segs in segments.values() for seg in segs]


def map_exercises(points: list, tz: str) -> list[dict]:
    """Exercises on their local start day."""
    out: dict[str, dict] = {}
    for p in points:
        o = at(p, 'exercise')
        start = secs(at(o, 'interval.startTime'))
        end = secs(at(o, 'interval.endTime'))
        if not is_obj(o) or start is None or end is None or end < start:
            continue
        eid = point_id(p, 'exercise', start)
        active = duration_s(o.get('activeDuration'))
        out[eid] = {
            'id': eid,
            'day': local_day(start, tz),
            'start_at': start,
            'end_at': end,
            'exercise_type': str_(o.get('exerciseType')) or 'UNSPECIFIED',
            'name': str_(o.get('displayName')),
            'calories': num(at(o, 'metricsSummary.caloriesKcal')),
            'distance_m': per(num(at(o, 'metricsSummary.distanceMillimeters')), 1000),
            'source': platform(p) or 'google',
            # Ojas addition: offsets, active duration and the raw point, which our activity calculators read.
            'start_offset_min': offset_min(at(o, 'interval.startUtcOffset'), start, tz),
            'end_offset_min': offset_min(at(o, 'interval.endUtcOffset'), end, tz),
            'active_duration_s': None if active is None else js_round(active),
            'raw': p,
        }
    return list(out.values())


# --- Ojas additions: 5-minute HRV and activity levels ------------------------------------------------

def map_hrv(points: list, tz: str) -> dict[int, dict]:
    """Ojas addition: 5-minute heart-rate-variability windows, unix second -> hrv_samples row. A point without
    a time or a non-negative RMSSD is skipped; a repeated second keeps the last point."""
    out: dict[int, dict] = {}
    for p in points:
        o = at(p, 'heartRateVariability')
        ts = secs(at(o, 'sampleTime.physicalTime'))
        rmssd = num(at(o, 'rootMeanSquareOfSuccessiveDifferencesMilliseconds'))
        if ts is None or rmssd is None or rmssd < 0:
            continue
        out[ts] = {'ts': ts, 'rmssd_ms': rmssd,
                   'utc_offset_min': offset_min(at(o, 'sampleTime.utcOffset'), ts, tz), 'raw': p}
    return out


ACTIVITY_LEVELS = {'SEDENTARY': 'sedentary', 'LIGHTLY_ACTIVE': 'light', 'MODERATELY_ACTIVE': 'moderate',
                   'VERY_ACTIVE': 'very_active'}


def map_activity_levels(points: list, tz: str) -> list[dict]:
    """Ojas addition: activity-level intervals (as the old store kept them), keyed by start. An unknown level or
    an empty interval is skipped."""
    out: dict[int, dict] = {}
    for p in points:
        o = at(p, 'activityLevel')
        start = secs(at(o, 'interval.startTime'))
        end = secs(at(o, 'interval.endTime'))
        level = ACTIVITY_LEVELS.get(str(at(o, 'activityLevelType')))
        if start is None or end is None or end <= start or level is None:
            continue
        out[start] = {'start_at': start, 'end_at': end, 'level': level,
                      'utc_offset_min': offset_min(at(o, 'interval.startUtcOffset'), start, tz)}
    return list(out.values())


# --- Extra metrics (shown, not scored) ---------------------------------------------------------------

def _active_minutes(o: Obj) -> dict:
    def by(level: str):
        return total(*(int_(at(r, 'activeMinutesSum')) for r in as_list(o.get('activeMinutesRollupByActivityLevel'))
                       if at(r, 'activityLevel') == level))
    return {'active_minutes': total(by('MODERATE'), by('VIGOROUS')), 'light_minutes': by('LIGHT')}


# `dailyRollUp` value -> extra metric values, per Google type. Paths from the `{Type}RollupValue` reference pages.
EXTRA: dict[str, Callable[[Obj], dict]] = {
    'distance': lambda o: {'distance': per(num(o.get('millimetersSum')), 1e6)},
    'floors': lambda o: {'floors': int_(o.get('countSum'))},
    'altitude': lambda o: {'elevation': per(num(o.get('gainMillimetersSum')), 1000)},
    'active-zone-minutes': lambda o: {'azm': total(int_(o.get('sumInFatBurnHeartZone')), int_(o.get('sumInCardioHeartZone')),
                                                   int_(o.get('sumInPeakHeartZone')))},
    'active-minutes': _active_minutes,
    'active-energy-burned': lambda o: {'active_calories': num(o.get('kcalSum'))},
    'sedentary-period': lambda o: {'sedentary_minutes': per(duration_s(o.get('durationSum')), 60)},
    'heart-rate': lambda o: {'avg_hr': num(o.get('beatsPerMinuteAvg'))},
    'hydration-log': lambda o: {'water': num(at(o, 'amountConsumed.millilitersSum'))},
    'nutrition-log': lambda o: {
        'calories_in': num(at(o, 'energy.kcalSum')),
        'carbs': num(at(o, 'totalCarbohydrate.gramsSum')),
        'fat': num(at(o, 'totalFat.gramsSum')),
        'protein': num(at(next((n for n in as_list(o.get('nutrients')) if at(n, 'nutrient') == 'PROTEIN'), None),
                          'quantity.gramsSum')),
    },
    'blood-glucose': lambda o: {'glucose': num(o.get('bloodGlucoseMilligramsPerDeciliterAvg'))},
    'core-body-temperature': lambda o: {'core_temp': num(o.get('temperatureCelsiusAvg'))},
    'swim-lengths-data': lambda o: {'swim_strokes': int_(o.get('strokeCountSum'))},
}
EXTRA_TYPES = list(EXTRA)


def map_extra(type_id: str, points: list) -> list[dict]:
    """`dailyRollUp` points -> one value per day and metric. Missing values are skipped, never written as 0."""
    out = []
    for p in points:
        day = civil(at(p, 'civilStartTime.date'))
        o = at(p, body_key(type_id))
        if not day or not is_obj(o):
            continue
        for key, value in EXTRA[type_id](o).items():
            if value is not None:
                out.append({'day': day, 'key': key, 'value': value})
    return out


def map_height(points: list) -> Optional[dict]:
    """The latest height reading, in cm (profile fallback when the user gave none)."""
    best = None
    for p in points:
        ts = secs(at(p, 'height.sampleTime.physicalTime'))
        mm = num(at(p, 'height.heightMillimeters'))
        if ts is not None and mm is not None and mm > 0 and (best is None or ts >= best['ts']):
            best = {'ts': ts, 'cm': js_round(mm) / 10}
    return best


def map_records(type_id: str, points: list, tz: str) -> list[dict]:
    """ECG readings and irregular rhythm notifications. The ECG waveform is never kept, only its result."""
    out = []
    for p in points:
        o = at(p, body_key(type_id))
        ts = secs(at(o, 'interval.startTime'))
        if not is_obj(o) or ts is None:
            continue
        kind = 'ecg' if type_id == 'electrocardiogram' else 'irn'
        data = ({'result': str_(o.get('resultClassification')) or 'RESULT_CLASSIFICATION_UNSPECIFIED',
                 'avgBpm': int_(o.get('beatsPerMinuteAvg'))} if kind == 'ecg'
                else {'alertWindows': len(as_list(o.get('alertWindows'))), 'endTs': secs(at(o, 'interval.endTime'))})
        out.append({'id': point_id(p, kind, ts), 'kind': kind, 'ts': ts, 'day': local_day(ts, tz), 'data': data})
    return out
