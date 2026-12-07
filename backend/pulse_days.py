"""Per-day inputs and results for the Phase 4 pulse features on Postgres (pulse_days, pulse_day_minutes; 0004).

For each local day from the user's first heart-rate day this computes, as pulse's pipeline does
(src/server/pipeline/stage1.ts and scores.ts): the HR sample count and minutes with HR before and after noon,
the Stress Monitor's still mask and day aggregate (stage 1), the day's stress against the fold of earlier days'
aggregates (stage 2), and the Sleep Regularity Index.

Rules, following strain_days.py:
- A past day is finalized once and never recomputed: only finalized rows are stored. A day is finalized only when
  its inputs are in storage (`ready_days`) and every earlier day is finalized too, because a day's stress rests on
  the fold of all earlier days' aggregates: a frozen result never rests on a value that can still change.
- Only days whose boundaries in the request's time zone are those of the user's stored zone are finalized.
- Today and other unfinalized days are computed on read, kept RECENT_SECONDS in process.
- Heart rate older than sync/worker.RAW_HR_DAYS is compacted to rounded minute means, which compaction does not wait
  for here; a day finalized from compacted heart rate records `hr_source: minute` in params.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import json
import math
import time as _time
from typing import Optional

import pulse_scoring as ps

VERSION = 'pulse-days-v1'
RECENT_SECONDS = 60
BATCH_DAYS = 30
# A day is final once every input has synced this long past its end: the night that starts on the day (an
# exclusion for its stress) ends the next morning.
READY_LAG_S = 18 * 3600

_recent: OrderedDict = OrderedDict()
_locks: dict = {}


@dataclass
class Day:
    day: date
    start: float
    end: float
    hr_count: int = 0
    hr_minutes_am: int = 0
    hr_minutes_pm: int = 0
    day_aggregate: Optional[float] = None
    sri: Optional[float] = None
    stress: dict = field(default_factory=dict)   # pulse StressRow (+ hourly, baseline), see pulse_scoring.stage2
    finalized: bool = False
    minute_hr: Optional[list] = None              # only when asked for (load's `minutes_for`)
    stress_minutes: Optional[list] = None         # 0-3 rounded to 2 dp, as pulse stores its stress series
    still: Optional[list] = field(default=None, repr=False)


def bounds(day: date, tz) -> tuple[float, float]:
    return (datetime.combine(day, time.min, tzinfo=tz).timestamp(),
            datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).timestamp())


def forget_recent(user_id: int) -> None:
    for key in [k for k in list(_recent) if k[0] == user_id]:
        _recent.pop(key, None)


# --- SQL (one connection each; run in a thread) ------------------------------------------------------

def first_hr_ts(conn, user_id: int) -> Optional[int]:
    from sync import samples
    span = samples.sample_range(conn, 'hr', user_id)
    return span['min'] if span else None


def read_rows(conn, user_id: int, start: date, end: date) -> dict[date, Day]:
    rows = conn.execute('SELECT day, hr_count, hr_minutes_am, hr_minutes_pm, day_aggregate, sri, stress::text '
                        'FROM pulse_days WHERE user_id = %s AND day >= %s AND day <= %s', (user_id, start, end)).fetchall()
    return {d: Day(d, 0, 0, n, am, pm, agg, sri, json.loads(s), True) for d, n, am, pm, agg, sri, s in rows}


def read_minutes(conn, user_id: int, days: list[date]) -> dict[date, tuple[list, list]]:
    if not days:
        return {}
    rows = conn.execute('SELECT day, hr, stress FROM pulse_day_minutes WHERE user_id = %s AND day = ANY(%s)',
                        (user_id, days)).fetchall()
    return {d: (list(hr), list(st)) for d, hr, st in rows}


def read_inputs(conn, user_id: int, lo: float, hi: float):
    """Heart rate (ts, bpm), steps per minute {ts: n}, and sleep and exercise intervals touching [lo, hi)."""
    from sync import samples
    hr = [(ts, v[0]) for ts, v in samples.read_samples(conn, 'hr', user_id, int(lo), int(math.ceil(hi)))]
    steps = dict(samples.read_samples(conn, 'steps', user_id, int(lo), int(math.ceil(hi))))
    lo_t, hi_t = datetime.fromtimestamp(lo, timezone.utc), datetime.fromtimestamp(hi, timezone.utc)
    intervals = []
    for table in ('sleep_sessions', 'exercises'):
        intervals += [(a.timestamp(), b.timestamp()) for a, b in conn.execute(
            f'SELECT start_at, end_at FROM {table} WHERE user_id = %s AND end_at > %s AND start_at < %s',
            (user_id, lo_t, hi_t)).fetchall()]
    return hr, steps, intervals


def read_sessions_by_day(conn, user_id: int, first: date, last: date) -> dict[date, list[tuple[float, float]]]:
    """Every sleep session (naps included) by local wake day, for the SRI."""
    out: dict[date, list] = {}
    for day, a, b in conn.execute('SELECT day, start_at, end_at FROM sleep_sessions WHERE user_id = %s '
                                  'AND day >= %s AND day <= %s ORDER BY start_at', (user_id, first, last)).fetchall():
        out.setdefault(day, []).append((a.timestamp(), b.timestamp()))
    return out


def ready_days(conn, user_id: int, days: list[date], tz) -> set[date]:
    """Past days whose inputs are in storage, in the user's stored zone: heart rate, steps, exercise and sleep
    synced, a sleep-RHR step (it runs after every pull) succeeded, and a heart-rate sample stored, all
    READY_LAG_S past the day's end."""
    if not days:
        return set()
    from zoneinfo import ZoneInfo
    from sync.worker import user_time_zone
    stored = ZoneInfo(user_time_zone(conn, user_id))
    state = {kind: (through, success) for kind, through, success in conn.execute(
        'SELECT data_type, synced_through, last_success_at FROM sync_state WHERE user_id = %s '
        "AND data_type IN ('heart-rate', 'exercise', 'steps', 'sleep', 'sleep-rhr')", (user_id,)).fetchall()}
    newest = conn.execute(
        "SELECT (bucket - date '1970-01-01') * 86400 + offsets[array_length(offsets, 1)] FROM hr_days "
        'WHERE user_id = %s ORDER BY bucket DESC LIMIT 1', (user_id,)).fetchone()
    marks = [state.get(k, (None, None))[0] for k in ('heart-rate', 'exercise', 'steps', 'sleep')]
    marks.append(state.get('sleep-rhr', (None, None))[1])
    if newest is None or newest[0] is None or any(m is None for m in marks):
        return set()
    through = min(min(m.timestamp() for m in marks), int(newest[0]))
    return {d for d in days if bounds(d, tz) == bounds(d, stored) and through >= bounds(d, tz)[1] + READY_LAG_S}


def compacted_days(conn, user_id: int, days: list[date], tz) -> set[date]:
    from sync.samples import bucket_of
    from sync.time import bucket_date
    if not days:
        return set()
    lo, hi = bounds(min(days), tz)[0], bounds(max(days), tz)[1]
    minute = {b for (b,) in conn.execute('SELECT bucket FROM hr_days WHERE user_id = %s AND minute AND bucket >= %s '
                                         'AND bucket <= %s', (user_id, bucket_date(bucket_of(lo)),
                                                              bucket_date(bucket_of(hi - 1)))).fetchall()}
    out = set()
    for d in days:
        a, b = bounds(d, tz)
        if {bucket_date(bucket_of(a)), bucket_date(bucket_of(b - 1))} & minute:
            out.add(d)
    return out


def finalize(conn, user_id: int, rows: list[Day], params: dict, compacted: set[date]) -> None:
    """Writes finalized rows; an existing row is kept (finalize-once)."""
    with conn.transaction():
        for d in rows:
            written = conn.execute(
                'INSERT INTO pulse_days (user_id, day, hr_count, hr_minutes_am, hr_minutes_pm, day_aggregate, sri, '
                'stress, params) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb) '
                'ON CONFLICT (user_id, day) DO NOTHING RETURNING day',
                (user_id, d.day, d.hr_count, d.hr_minutes_am, d.hr_minutes_pm, d.day_aggregate, d.sri,
                 json.dumps(d.stress, allow_nan=False),
                 json.dumps({**params, 'hr_source': 'minute' if d.day in compacted else 'raw'}))).fetchone()
            if written:
                conn.execute('INSERT INTO pulse_day_minutes (user_id, day, hr, stress) VALUES (%s, %s, %s::real[], %s::real[])',
                             (user_id, d.day, d.minute_hr, d.stress_minutes))


# --- Computing ----------------------------------------------------------------------------------------

def compute_stage1(days: list[Day], hr, steps, intervals) -> None:
    """pulse stage1Day for each day, from inputs read over all of them."""
    for d in days:
        day_steps = {}
        for ts, n in steps.items():
            if d.start <= ts < d.end:
                day_steps[math.floor((ts - d.start) / 60)] = n
        excluded = [(a, b) for a, b in intervals if b > d.start and a < d.end]
        s1 = ps.stage1(d.start, d.end, [x for x in hr if d.start <= x[0] < d.end], day_steps, excluded)
        d.hr_count, d.hr_minutes_am, d.hr_minutes_pm = s1.hr_count, s1.hr_minutes_am, s1.hr_minutes_pm
        d.day_aggregate, d.minute_hr, d.still = s1.day_aggregate, s1.minute_hr, s1.still


def compute_stage2(d: Day, prior_aggregates: list) -> None:
    st, row = ps.stage2(d.start, d.end, d.still or [], prior_aggregates)
    d.stress = row
    d.stress_minutes = [None if v is None else ps.js_round(v, 2) for v in st.minutes]


def _sri_window_start(d: Day, tz) -> float:
    """pulse scores.ts: noon = localMidnight(day - 7) + 12 h (absolute time, as pulse, on DST days too)."""
    return bounds(d.day - timedelta(days=7), tz)[0] + 12 * 3600


def compute(conn, user_id: int, tz, through: date, now: float, recent_key: str,
            minutes_for: frozenset = frozenset(), persist: bool = True) -> dict[date, Day]:
    """Every day from the first heart-rate day to `through` (see the module rules). Runs on one connection."""
    first_ts = first_hr_ts(conn, user_id)
    if first_ts is None:
        return {}
    first = datetime.fromtimestamp(first_ts, tz).date()
    if first > through:
        return {}
    today = datetime.fromtimestamp(now, tz).date()
    days = [first + timedelta(days=i) for i in range((through - first).days + 1)]
    out = read_rows(conn, user_id, first, through)
    checked = _time.monotonic()
    for day in days:
        cached = _recent.get((user_id, day, recent_key, day == today))
        if day not in out and cached and cached[0] > checked:
            out[day] = cached[1]
    for day, d in out.items():
        d.start, d.end = bounds(day, tz)
    missing = [day for day in days if day not in out]
    computed: dict[date, Day] = {}
    for i in range(0, len(missing), BATCH_DAYS):
        batch = [Day(day, *bounds(day, tz)) for day in missing[i:i + BATCH_DAYS]]
        hr, steps, intervals = read_inputs(conn, user_id, min(d.start for d in batch), max(d.end for d in batch))
        compute_stage1(batch, hr, steps, intervals)
        computed.update((d.day, d) for d in batch)
    if computed:
        # Stage 2 and the SRI in day order: each folds or reads only earlier days.
        aggregates = []
        minutes = {}
        for day in days:
            d = out.get(day) or computed[day]
            minutes[day] = (d.hr_minutes_am, d.hr_minutes_pm)
        sessions = read_sessions_by_day(conn, user_id, min(computed) - timedelta(days=7), max(computed))
        for day in days:
            d = out.get(day) or computed[day]
            if day in computed:
                compute_stage2(d, aggregates)
                d.sri = ps.sleep_regularity_index(
                    [s for k in range(-7, 1) for s in sessions.get(day + timedelta(days=k), [])],
                    _sri_window_start(d, tz), ps.sri_covered(minutes, day))
            aggregates.append(d.day_aggregate)
        ready = ready_days(conn, user_id, [day for day in computed if day < today], tz) if persist else set()
        rows, prefix = [], True
        for day in days:
            if day in out:
                prefix = prefix and out[day].finalized
                continue
            if prefix and day in ready:
                rows.append(computed[day])
                computed[day].finalized = True
            else:
                prefix = False
                _recent[(user_id, day, recent_key, day == today)] = (_time.monotonic() + RECENT_SECONDS, computed[day])
        for d in computed.values():
            d.still = None  # only stage 2 reads it; not kept in the cache
        while len(_recent) > 4096:
            _recent.popitem(last=False)
        if rows:
            finalize(conn, user_id, rows, {'version': VERSION, 'time_zone': str(tz)},
                     compacted_days(conn, user_id, [d.day for d in rows], tz))
        out.update(computed)
    stored = read_minutes(conn, user_id, [day for day in minutes_for if day in out and out[day].finalized
                                          and out[day].minute_hr is None])
    for day, (hr, st) in stored.items():
        out[day].minute_hr, out[day].stress_minutes = hr, st
    return out


async def load(client, tz, through: date, now: Optional[float] = None, *, minutes_for=()) -> dict[date, Day]:
    """`compute` for a PostgresHealthClient, one at a time per user."""
    from pg_source import connection
    user = client.user_id
    now = _time.time() if now is None else now
    recent_key = f'{VERSION}|{tz}'
    persist = getattr(client, 'persist_strain', True)

    def call():
        with connection() as conn:
            return compute(conn, user, tz, through, now, recent_key, frozenset(minutes_for), persist)
    lock = _locks.setdefault((asyncio.get_running_loop(), user), asyncio.Lock())
    async with lock:
        return await asyncio.to_thread(call)


def compute_in_memory(days: list[date], tz, hr, steps, intervals, sessions_by_day) -> dict[date, Day]:
    """The same per-day results from in-memory inputs (synthetic demo data); nothing is stored."""
    out = {day: Day(day, *bounds(day, tz)) for day in days}
    compute_stage1(list(out.values()), hr, steps, intervals)
    minutes = {day: (d.hr_minutes_am, d.hr_minutes_pm) for day, d in out.items()}
    aggregates = []
    for day in days:
        d = out[day]
        compute_stage2(d, aggregates)
        d.sri = ps.sleep_regularity_index([s for k in range(-7, 1) for s in sessions_by_day.get(day + timedelta(days=k), [])],
                                          _sri_window_start(d, tz), ps.sri_covered(minutes, day))
        aggregates.append(d.day_aggregate)
    return out


# --- Sleep need and debt (pulse scores.ts scoreSleep), straight from sleep_sessions ---------------------

def read_sleep_nights(conn, user_id: int, through: date, mains: int = 40) -> list[ps.SleepNight]:
    """The latest `mains` wake days with a main sleep up to `through` (its asleep minutes as pulse's nightOf: the
    staged light + deep + REM time when stages succeeded and segments exist, else the session's asleep minutes), and
    the day before each one's naps (asleep minutes of the day's other sessions)."""
    rows = conn.execute(
        'WITH m AS (SELECT DISTINCT ON (day) id, day, stages_status, asleep_min FROM sleep_sessions '
        'WHERE user_id = %s AND is_main AND day <= %s ORDER BY day DESC, (end_at - start_at) DESC, id LIMIT %s) '
        'SELECT m.day, m.stages_status, m.asleep_min, '
        '(SELECT count(*) FROM sleep_segments g WHERE g.user_id = %s AND g.session_id = m.id), '
        "(SELECT sum(extract(epoch FROM g.end_at - g.start_at)) FROM sleep_segments g WHERE g.user_id = %s "
        "AND g.session_id = m.id AND g.stage IN ('light', 'deep', 'rem')) FROM m",
        (user_id, through, mains, user_id, user_id)).fetchall()
    if not rows:
        return []
    naps = dict(conn.execute(
        'SELECT day, sum(coalesce(asleep_min, 0)) FROM sleep_sessions WHERE user_id = %s AND NOT is_main '
        'AND day >= %s AND day <= %s GROUP BY day', (user_id, min(r[0] for r in rows) - timedelta(days=1), through)).fetchall())
    nights = {}
    for day, status, asleep, segments, staged_s in rows:
        minutes = float(staged_s or 0) / 60 if status == 'SUCCEEDED' and segments else float(asleep or 0)
        nights[day] = ps.SleepNight(day, minutes, float(naps.get(day, 0)))
    for day, nap in naps.items():
        if day not in nights:
            nights[day] = ps.SleepNight(day, None, float(nap))
    return sorted(nights.values(), key=lambda n: n.day)


async def sleep_debt(client, day: date, age) -> ps.SleepDebt:
    from pg_source import run
    return ps.sleep_debt(await run(read_sleep_nights, client.user_id, day), day, age)


def need_result(debt: ps.SleepDebt, tonight: bool = False):
    """pulse's need and debt in the shape the Sleep screen reads (sleep_need.SleepNeedResult): the need is all
    baseline (pulse adds no strain or debt to it), and sleep_debt_min is pulse's ledger debt."""
    from sleep_need import SleepNeedResult
    need = (debt.tonight_need_hours if tonight else debt.need_hours) * 60
    return SleepNeedResult(baseline_min=need, strain_add_min=0.0, debt_add_min=0.0, nap_credit_min=0.0,
                           total_need_min=need, sleep_debt_min=debt.debt_min)


# --- SRI and wear streak -----------------------------------------------------------------------------

async def sri_by_day(client, tz, start: date, end: date, now: Optional[float] = None) -> dict[date, Optional[float]]:
    days = await load(client, tz, end, now)
    return {day: d.sri for day, d in days.items() if start <= day <= end}


async def wear_streak(client, tz, today: date, now: Optional[float] = None) -> Optional[dict]:
    days = await load(client, tz, today, now)
    rows = [(day, d.hr_count, d.hr_minutes_am + d.hr_minutes_pm) for day, d in sorted(days.items(), reverse=True)]
    return ps.wear_streak(rows, today)
