"""Daily Strain on Postgres (strain_days), replacing the SQLite calculated_days / finalized-strain cache.

Rules (scoring-input-inventory.md, "Behaviour rules"):
- A past day is finalized once and then never recomputed. Finalized rows are looked up by (user, day) only, so a
  later change of age, sex, time zone or max HR never misses or replaces them; `params` records what they used.
- A day is finalized, as the old previous-day sync did, only after it has ended, with a real score (strain not None,
  coverage > 0: no fabricated zero), and only once its inputs are in storage, checked before they are read: the
  heart-rate and exercise sync cursors are past the day's end, a heart-rate sample after the day's end is stored
  (the band has uploaded past it), a sleep resting-HR step (it runs after every job of a pull) succeeded after the
  day's end, and none of the day's heart rate is compacted to minutes.
- Only days whose boundaries in the request's time zone are those of the user's stored zone (the one
  sync/samples.compact_hr judges days in) are finalized; any other request computes without writing.
- Today (and a past day not yet finalizable) is recomputed on read from Postgres inputs, kept RECENT_SECONDS in
  process. So a new max HR (a request parameter) applies from today onward: finalized days keep theirs.
- sync/samples.compact_hr compacts a UTC day only when every local day it touches has a finalized row here.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
import time as _time

from strain import StrainConfig

VERSION = 'strain-v3-midnight'
RECENT_SECONDS = 60

log = logging.getLogger('uvicorn.error')

_recent: OrderedDict = OrderedDict()
_locks: dict = {}


def forget_recent(user_id: int) -> None:
    """Drops the user's recomputed (not finalized) days. Safe from the sync worker's thread: it iterates a copy."""
    for key in [k for k in list(_recent) if k[0] == user_id]:
        _recent.pop(key, None)


def params_of(client, age, config, hr_max) -> dict:
    return {'version': VERSION, 'age': age, 'sex': getattr(client, 'strain_sex', 'm'),
            'sex_defaulted': getattr(client, 'strain_sex_defaulted', True),
            'time_zone': str(getattr(client, 'strain_timezone', timezone.utc)), 'hr_max': hr_max,
            'config': repr(config)}


def _encode(value) -> str:
    from strain_service import _encode_day
    return json.dumps(value, default=_encode_day, allow_nan=False)


def _decode(text: str):
    from strain_service import _decode_day
    return json.loads(text, object_hook=_decode_day)


# --- SQL (one connection each; run in a thread) ------------------------------------------------------

def read_finalized(conn, user_id: int, start: date, end: date) -> dict:
    rows = conn.execute('SELECT day, result::text FROM strain_days WHERE user_id = %s AND finalized '
                        'AND day >= %s AND day <= %s', (user_id, start, end)).fetchall()
    return {day: _decode(text) for day, text in rows}


def _bounds(day: date, tz) -> tuple[float, float]:
    return (datetime.combine(day, time.min, tzinfo=tz).timestamp(),
            datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).timestamp())


def finalizable(conn, user_id: int, days: list[date], tz) -> set[date]:
    """The past days whose inputs are fully in storage, in the user's stored zone (see the module rules)."""
    if not days:
        return set()
    from zoneinfo import ZoneInfo
    from sync.samples import bucket_of
    from sync.time import bucket_date
    from sync.worker import user_time_zone
    stored = ZoneInfo(user_time_zone(conn, user_id))
    state = {kind: (through, success) for kind, through, success in conn.execute(
        'SELECT data_type, synced_through, last_success_at FROM sync_state WHERE user_id = %s '
        "AND data_type IN ('heart-rate', 'exercise', 'sleep-rhr')", (user_id,)).fetchall()}
    newest = conn.execute(
        "SELECT (bucket - date '1970-01-01') * 86400 + offsets[array_length(offsets, 1)] FROM hr_days "
        'WHERE user_id = %s ORDER BY bucket DESC LIMIT 1', (user_id,)).fetchone()
    marks = [state.get('heart-rate', (None,))[0], state.get('exercise', (None,))[0],
             state.get('sleep-rhr', (None, None))[1]]
    if newest is None or newest[0] is None or any(mark is None for mark in marks):
        return set()
    stored_through = min(min(mark.timestamp() for mark in marks), int(newest[0]))
    ready = set()
    for day in days:
        if _bounds(day, tz) != _bounds(day, stored):
            continue  # another zone's days: compaction judges days in the stored zone
        start = datetime.combine(day, time.min, tzinfo=tz)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
        if stored_through < end.timestamp():
            continue
        compacted = conn.execute(
            'SELECT 1 FROM hr_days WHERE user_id = %s AND minute AND bucket >= %s AND bucket <= %s LIMIT 1',
            (user_id, bucket_date(bucket_of(start.timestamp())), bucket_date(bucket_of(end.timestamp() - 1)))).fetchone()
        if compacted is None:
            ready.add(day)
    return ready


def finalize(conn, user_id: int, day: date, value: dict, params: dict):
    """Writes a finalized row unless one exists; returns the stored value (the earlier one if there was)."""
    with conn.transaction():
        written = conn.execute(
            'INSERT INTO strain_days (user_id, day, result, params, finalized, finalized_at, updated_at) '
            'VALUES (%s, %s, %s::jsonb, %s::jsonb, true, now(), now()) '
            'ON CONFLICT (user_id, day) DO UPDATE SET result = excluded.result, params = excluded.params, '
            'finalized = true, finalized_at = excluded.finalized_at, updated_at = now() '
            'WHERE NOT strain_days.finalized RETURNING result::text',
            (user_id, day, _encode(value), json.dumps(params))).fetchone()
        if written is None:
            written = conn.execute('SELECT result::text FROM strain_days WHERE user_id = %s AND day = %s',
                                   (user_id, day)).fetchone()
    return _decode(written[0])


# --- Loading -----------------------------------------------------------------------------------------

async def load_strain_days(client, start: date, end: date, now: datetime, age, config=StrainConfig()):
    """strain_service.load_strain_days for PostgresHealthClient: (values by day, sessions)."""
    from pg_source import connection
    from strain_service import calculate_days, fetch_strain_inputs

    tz = getattr(client, 'strain_timezone', timezone.utc)
    sex = getattr(client, 'strain_sex', 'm')
    defaulted = getattr(client, 'strain_sex_defaulted', True)
    hr_max = getattr(client, 'strain_hr_max', None)
    user = client.user_id
    params = params_of(client, age, config, hr_max)
    recent_key = json.dumps(params, sort_keys=True)
    today = now.astimezone(tz).date()
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]

    def run(function, *args):
        def call():
            with connection() as conn:
                return function(conn, user, *args)
        return asyncio.to_thread(call)

    lock = _locks.setdefault((asyncio.get_running_loop(), user), asyncio.Lock())
    async with lock:
        values = await run(read_finalized, start, end)
        checked = _time.monotonic()
        for day in days:
            cached = _recent.get((user, day, recent_key, day == today))
            if day not in values and cached and cached[0] > checked:
                values[day] = cached[1]
        missing = [day for day in days if day not in values]
        if missing:
            # Readiness is checked before the inputs are read, so a sync landing in between cannot be missed.
            past = [day for day in missing if day < today]
            ready = await run(finalizable, past, tz) if getattr(client, 'persist_strain', True) else set()
            # Contiguous runs, so finalized days between (say) unworn early days and today are not re-read.
            runs = []
            for day in missing:
                if runs and day == runs[-1][1] + timedelta(days=1):
                    runs[-1][1] = day
                else:
                    runs.append([day, day])
            for lower, upper in runs:
                inputs = await fetch_strain_inputs(client, lower, upper)
                calculated = await asyncio.to_thread(calculate_days, lower, upper, now, tz, age, sex, defaulted,
                                                     inputs, config, None, hr_max)
                for day, value in calculated.items():
                    window = value['day_window']
                    value['_sessions'] = [s for s in inputs[1] if s['end'] >= window['start'] and s['start'] <= window['end']]
                    if day in ready and value['strain'] is not None and value['coverage'] > 0:
                        try:
                            values[day] = await run(finalize, day, value, params)
                            continue
                        except ValueError:  # not representable as JSON (NaN); stays recomputed on read
                            log.warning('Strain for a past day could not be saved')
                    # Keyed by whether the day was today: after midnight its partial value is not reused.
                    _recent[(user, day, recent_key, day == today)] = (_time.monotonic() + RECENT_SECONDS, value)
                    while len(_recent) > 1024:
                        _recent.popitem(last=False)
                    values[day] = value
        sessions = {}
        for value in values.values():
            for session in value.get('_sessions', []):
                sessions[(session['start'], session['end'], session['activity_name'])] = session
        return {day: values[day] for day in days}, list(sessions.values())
