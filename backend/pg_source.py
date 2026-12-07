"""Postgres-backed health reads in the shapes GoogleHealthClient returns (migration phase 3a).

`PostgresHealthClient` subclasses GoogleHealthClient and replaces only its data access (`_points`,
`_fetch_points`, `get_daily_steps`, ...): every `get_*` parser is inherited, so callers receive exactly the
Python shapes they receive today. Points are rebuilt from what backend/sync stores:

- sleep and exercise: the raw Google point kept in `raw`, filtered on its own civil times and offsets (never on the
  `day` / `is_main` columns, which follow the profile time zone and pulse's main-sleep rule);
- heart rate (hr_days), 5-minute HRV (hrv_samples, raw when kept) and activity levels: rebuilt per sample with
  that sample's own UTC offset;
- daily summaries: rebuilt from daily_metrics, omitting fields whose column is NULL;
- resting HR: only our sleep resting HR (sleep_rhr, method ASLEEP_TIME_WEIGHTED_V1), as
  GoogleHealthClient._points serves it, never Google's daily value.

It never calls Google. Storage holds only the FITBIT platform's points (sync/client.fitbit_only), from plain
`list` calls; GoogleHealthClient asks `:reconcile` with the wearables family. 5-minute HRV is stored only inside
main-sleep windows (sync.Writer.fetch_hrv).
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import os
import re
from typing import Optional

from google_health_client import GoogleHealthClient
from health_read_store import clock, point_clock


UTC = timezone.utc
DAY = timedelta(days=1)

# Data type -> (Google body key, {Google field: daily_metrics column}). Only types our callers read.
DAILY = {
    'daily-heart-rate-variability': ('dailyHeartRateVariability', {
        'averageHeartRateVariabilityMilliseconds': 'hrv_ms',
        'deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds': 'hrv_deep_ms',
        'nonRemHeartRateBeatsPerMinute': 'non_rem_hr'}),
    'daily-respiratory-rate': ('dailyRespiratoryRate', {'breathsPerMinute': 'resp_bpm'}),
    'daily-sleep-temperature-derivations': ('dailySleepTemperatureDerivations', {
        'nightlyTemperatureCelsius': 'nightly_temp_c',
        'baselineTemperatureCelsius': 'temp_baseline_c',
        'relativeNightlyStddev30dCelsius': 'temp_sd_c'}),
    'daily-oxygen-saturation': ('dailyOxygenSaturation', {'averagePercentage': 'spo2_pct'}),
    'daily-vo2-max': ('dailyVo2Max', {'vo2Max': 'vo2max_daily', 'estimated': 'vo2max_estimated'}),
}

ACTIVITY_LEVELS = {'sedentary': 'SEDENTARY', 'light': 'LIGHTLY_ACTIVE', 'moderate': 'MODERATELY_ACTIVE',
                   'very_active': 'VERY_ACTIVE'}

_TWO_SIDED = re.compile(r'([a-z0-9_.]+) >= "([^"]+)" AND \1 < "([^"]+)"')
_UPPER_ONLY = re.compile(r'([a-z0-9_.]+) < "([^"]+)"')


# --- Connections -------------------------------------------------------------------------------------

def _pool_connection():
    from pg.db import pool
    return pool().connection()


# Tests replace this with a provider yielding their rolled-back connection.
connection_provider = _pool_connection


@contextmanager
def connection():
    with connection_provider() as conn:
        yield conn


def data_backend() -> str:
    """DATA_BACKEND: `postgres` (default) or `legacy` (GoogleHealthClient with its SQLite cache)."""
    value = os.getenv('DATA_BACKEND', 'postgres').strip().lower()
    return value if value in ('postgres', 'legacy') else 'postgres'


def database_configured() -> bool:
    from pg.db import database_url
    try:
        database_url()
    except RuntimeError:
        return False
    return True


def grant_user_id(health_user_id: str) -> Optional[int]:
    """Our Postgres user for a Google Health identity with a live (unrevoked) grant, else None."""
    with connection() as conn:
        row = conn.execute(
            'SELECT u.user_id FROM users u JOIN oauth_tokens t USING (user_id) '
            'WHERE u.google_health_user_id = %s AND t.revoked_at IS NULL', (health_user_id,)).fetchone()
    return row[0] if row else None


def sync_status(user_id: int) -> dict:
    """/api/data/status for the Postgres source: the newest successful sync of any type, and how many types
    have sync state."""
    with connection() as conn:
        last, types = conn.execute('SELECT max(last_success_at), count(*) FROM sync_state WHERE user_id = %s',
                                   (user_id,)).fetchone()
    return {'last_synced_at': last.isoformat() if last else None, 'stored_ranges': types}


# --- Filters -----------------------------------------------------------------------------------------

def parse_filter(expression: str) -> Optional[tuple[str, Optional[str], str]]:
    """(field, lower, upper) of a Google filter, bounds as naive UTC (physical) or naive wall time (civil/date)
    in health_read_store.clock form; lower is None for an upper-only filter. None when unreadable or empty."""
    match = _TWO_SIDED.fullmatch(expression)
    try:
        if match:
            field, lower, upper = match.groups()
            lower, upper = clock(lower), clock(upper)
            return (field, lower, upper) if lower < upper else None
        match = _UPPER_ONLY.fullmatch(expression)
        if match:
            field, upper = match.groups()
            return field, None, clock(upper)
    except ValueError:
        return None
    return None


def _naive(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _instant(text: str) -> datetime:
    return _naive(text).replace(tzinfo=UTC)


def _within(stamp: Optional[str], lower: Optional[str], upper: str) -> bool:
    return stamp is not None and (lower is None or lower <= stamp) and stamp < upper


def _wall(ts: int, offset_min: int) -> str:
    """The sample's local wall time (its own offset) in clock() form."""
    return (datetime(1970, 1, 1) + timedelta(seconds=ts + offset_min * 60)).isoformat(timespec='microseconds')


def _utc(ts: int) -> str:
    return (datetime(1970, 1, 1) + timedelta(seconds=ts)).isoformat(timespec='microseconds')


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def _offset(minutes: int) -> str:
    return f'{minutes * 60}s'


def _sample_bounds(field: str, lower: Optional[str], upper: str) -> tuple[int, int]:
    """A unix-second window certainly containing every sample whose physical or civil time is in range
    (civil wall times are within ±1 day of UTC)."""
    margin = DAY if field.endswith(('civil_time', 'civil_start_time', 'civil_end_time')) else timedelta(0)
    low = int((_instant(lower) - margin).timestamp()) if lower else 0
    high = int((_instant(upper) + margin).timestamp())
    return low, high


# --- Reads (each runs on one connection; callers use asyncio.to_thread) ------------------------------

def hr_samples(conn, user_id: int, low: int, high: int) -> list[tuple[int, int, int]]:
    """(unix second, bpm, UTC offset minutes) with low <= ts < high, time ordered."""
    from sync import samples
    return [(ts, v[0], v[1]) for ts, v in samples.read_samples(conn, 'hr', user_id, low, high)]


def _heart_rate_points(conn, user_id, field, lower, upper):
    low, high = _sample_bounds(field, lower, upper)
    civil = field.endswith('civil_time')
    points = []
    for ts, bpm, offset in hr_samples(conn, user_id, low, high):
        if _within(_wall(ts, offset) if civil else _utc(ts), lower, upper):
            points.append({'dataSource': {'platform': 'FITBIT'}, 'heartRate': {
                'sampleTime': {'physicalTime': _iso(ts), 'utcOffset': _offset(offset)}, 'beatsPerMinute': bpm}})
    return points


def _hrv_points(conn, user_id, field, lower, upper):
    low, high = _sample_bounds(field, lower, upper)
    civil = field.endswith('civil_time')
    rows = conn.execute(
        'SELECT ts, rmssd_ms, utc_offset_min, raw FROM hrv_samples WHERE user_id = %s AND ts >= %s AND ts < %s '
        'ORDER BY ts', (user_id, datetime.fromtimestamp(low, UTC), datetime.fromtimestamp(high, UTC))).fetchall()
    points = []
    for stamp, rmssd, offset, raw in rows:
        ts = int(stamp.timestamp())
        if not _within(_wall(ts, offset) if civil else _utc(ts), lower, upper):
            continue
        points.append(raw if isinstance(raw, dict) else {'heartRateVariability': {
            'sampleTime': {'physicalTime': _iso(ts), 'utcOffset': _offset(offset)},
            'rootMeanSquareOfSuccessiveDifferencesMilliseconds': rmssd}})
    return points


def _activity_level_points(conn, user_id, field, lower, upper):
    low, high = _sample_bounds(field, lower, upper)
    civil = field.endswith('civil_start_time')
    rows = conn.execute(
        'SELECT start_at, end_at, level, utc_offset_min FROM activity_level_intervals '
        'WHERE user_id = %s AND start_at >= %s AND start_at < %s ORDER BY start_at',
        (user_id, datetime.fromtimestamp(low, UTC), datetime.fromtimestamp(high, UTC))).fetchall()
    points = []
    for start_at, end_at, level, offset in rows:
        start, end = int(start_at.timestamp()), int(end_at.timestamp())
        if not _within(_wall(start, offset) if civil else _utc(start), lower, upper):
            continue
        # Only the start's offset is stored; the end uses it too.
        points.append({'activityLevel': {
            'activityLevelType': ACTIVITY_LEVELS[level],
            'interval': {'startTime': _iso(start), 'endTime': _iso(end),
                         'startUtcOffset': _offset(offset), 'endUtcOffset': _offset(offset)}}})
    return points


def _session_points(conn, user_id, table, field, lower, upper):
    """Stored raw points of sleep_sessions / exercises, filtered exactly on their own civil or physical time."""
    column = 'end_at' if 'end_time' in field else 'start_at'
    low, high = _sample_bounds(field, lower, upper)
    rows = conn.execute(
        f'SELECT raw FROM {table} WHERE user_id = %s AND raw IS NOT NULL AND {column} >= %s AND {column} < %s '
        f'ORDER BY start_at, id',
        (user_id, datetime.fromtimestamp(low, UTC), datetime.fromtimestamp(high, UTC))).fetchall()
    return [raw for (raw,) in rows if _within(point_clock(raw, field), lower, upper)]


def _daily_points(conn, user_id, data_type, field, lower, upper):
    root, fields = DAILY[data_type]
    columns = ', '.join(fields.values())
    first = date.fromisoformat(lower[:10]) if lower else date(1900, 1, 1)
    rows = conn.execute(
        f'SELECT day, {columns} FROM daily_metrics WHERE user_id = %s AND day >= %s AND day <= %s ORDER BY day',
        (user_id, first, date.fromisoformat(upper[:10]))).fetchall()
    points = []
    for day, *values in rows:
        metric = {name: value for name, value in zip(fields, values) if value is not None}
        if not metric:
            continue
        point = {root: {'date': {'year': day.year, 'month': day.month, 'day': day.day}, **metric}}
        if _within(point_clock(point, field), lower, upper):
            points.append(point)
    return points


def _resting_hr_points(conn, user_id, lower, upper):
    """Our sleep resting HR only (sleep_rhr.METHOD), never Google's daily value."""
    from sleep_rhr import METHOD, saved_rhr_points
    first = date.fromisoformat(lower[:10]) if lower else date(1900, 1, 1)
    rows = conn.execute(
        'SELECT day, payload FROM sleep_rhr WHERE user_id = %s AND method = %s AND day >= %s AND day <= %s '
        'ORDER BY day', (user_id, METHOD, first, date.fromisoformat(upper[:10]))).fetchall()
    return saved_rhr_points([(day.isoformat(), payload) for day, payload in rows
                             if _within(clock(day.isoformat()), lower, upper)])


def read_points(conn, user_id: int, data_type: str, expression: str) -> list[dict]:
    """Google-shaped points of `data_type` matching a Google filter expression."""
    parsed = parse_filter(expression)
    if parsed is None:
        return []
    field, lower, upper = parsed
    if data_type == 'heart-rate':
        return _heart_rate_points(conn, user_id, field, lower, upper)
    if data_type == 'heart-rate-variability':
        return _hrv_points(conn, user_id, field, lower, upper)
    if data_type == 'activity-level':
        return _activity_level_points(conn, user_id, field, lower, upper)
    if data_type == 'sleep':
        return _session_points(conn, user_id, 'sleep_sessions', field, lower, upper)
    if data_type == 'exercise':
        return _session_points(conn, user_id, 'exercises', field, lower, upper)
    if data_type == 'daily-resting-heart-rate':
        return _resting_hr_points(conn, user_id, lower, upper)
    if data_type in DAILY:
        return _daily_points(conn, user_id, data_type, field, lower, upper)
    raise ValueError(f'No Postgres source for {data_type}')


def daily_steps(conn, user_id: int, start: date, end: date) -> dict[date, int]:
    """Wearable daily step totals (steps-daily roll-up, google-wearables family); absent days stay absent."""
    rows = conn.execute('SELECT day, steps FROM daily_metrics WHERE user_id = %s AND steps IS NOT NULL '
                        'AND day >= %s AND day <= %s ORDER BY day', (user_id, start, end)).fetchall()
    return {day: int(steps) for day, steps in rows}


def night_hrv_windows(conn, user_id: int, day: date) -> Optional[int]:
    """health_normalized_reads.night_hrv_windows on Postgres: valid 5-minute HRV windows in the longest main sleep
    whose end, in its own offset, falls on `day`. None means unknown (no main sleep or no windows)."""
    around = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    rows = conn.execute(
        'SELECT start_at, end_at, end_offset_min FROM sleep_sessions WHERE user_id = %s AND is_main '
        'AND end_at >= %s AND end_at < %s', (user_id, around - 2 * DAY, around + 2 * DAY)).fetchall()
    nights = [(a, b) for a, b, offset in rows
              if b.astimezone(timezone(timedelta(minutes=offset or 0))).date() == day]
    if not nights:
        return None
    start, end = max(nights, key=lambda night: night[1] - night[0])
    count = conn.execute('SELECT count(DISTINCT ts) FROM hrv_samples WHERE user_id = %s AND ts >= %s AND ts <= %s '
                         'AND rmssd_ms > 0', (user_id, start, end)).fetchone()[0]
    return count or None


# --- The client -------------------------------------------------------------------------------------

class PostgresHealthClient(GoogleHealthClient):
    """GoogleHealthClient's read interface served from Postgres. Never calls Google.

    `store`, `database` and `db_account` are the legacy SQLite objects kept for what phase 3a does not move
    (profile, effort ratings, check-ins, awake heart rate, sleep stress and stage-range results); health data
    is never read from them. `persist_strain = False` turns off strain_days finalization (parity runs)."""

    backend = 'postgres'

    def __init__(self, user_id: int, *, account_key: Optional[str] = None, store=None, database=None,
                 db_account=None, persist_strain: bool = True):
        self.user_id = user_id
        self.cache = False
        self.account_key = account_key or hashlib.sha256(f'postgres-user:{user_id}'.encode()).hexdigest()
        self.store, self.database, self.db_account = store, database, db_account
        self.persist_strain = persist_strain
        self.headers = {}

    async def _read(self, function, *args):
        def run():
            with connection() as conn:
                return function(conn, self.user_id, *args)
        return await asyncio.to_thread(run)

    async def _points(self, data_type: str, filter_expr: str, *, reconcile: bool = True) -> list[dict]:
        return await self._read(read_points, data_type, filter_expr)

    async def _fetch_points(self, data_type: str, filter_expr: str, *, reconcile: bool = True) -> list[dict]:
        # "Fresh" reads (awake heart rate) come from storage too: the sync worker is the only Google reader.
        return await self._points(data_type, filter_expr, reconcile=reconcile)

    async def get_daily_steps(self, start: date, end: date) -> dict[date, int]:
        return await self._read(daily_steps, start, end)

    async def _fetch_daily_steps(self, start: date, end: date) -> dict[date, int]:
        return await self.get_daily_steps(start, end)

    async def get_intraday_heart_rate(self, target_date: date, end_date: date | None = None, *,
                                      preserve_offset: bool = False) -> list[tuple[datetime, float]]:
        """GoogleHealthClient.get_intraday_heart_rate without building a dict per sample: samples whose wall time
        (in their own offset) is in [target_date, end_date + 1 day), as (local time, bpm), sorted."""
        lower = datetime.combine(target_date, datetime.min.time())
        upper = datetime.combine((end_date or target_date) + DAY, datetime.min.time())
        low = int((lower.replace(tzinfo=UTC) - DAY).timestamp())
        high = int((upper.replace(tzinfo=UTC) + DAY).timestamp())
        rows = await self._read(hr_samples, low, high)
        zones: dict[int, timezone] = {}
        out = []
        for ts, bpm, offset in rows:
            wall = datetime(1970, 1, 1) + timedelta(seconds=ts + offset * 60)
            if not lower <= wall < upper:
                continue
            if preserve_offset:
                zone = zones.get(offset) or zones.setdefault(offset, timezone(timedelta(seconds=offset * 60.0)))
                out.append((datetime.fromtimestamp(ts, zone), float(bpm)))
            else:
                out.append((wall, float(bpm)))
        return sorted(out)

    async def night_hrv_windows(self, day: date) -> Optional[int]:
        return await self._read(night_hrv_windows, day)

    async def get_health_user_id(self) -> str:
        raise RuntimeError('The Postgres source does not call Google')

    def remember_intraday(self, points):
        """Legacy hook for in-memory heart rate; storage already holds it."""

    def _invalidate_calculations(self):
        from strain_days import forget_recent
        forget_recent(self.user_id)
