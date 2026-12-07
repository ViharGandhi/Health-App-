"""Finalized per-day outcomes on Postgres (outcome_days, 0006): the daily rows that weekly/monthly reports, journal
impact and the Recovery forecast read (pulse's f.outcomes and f.reportRows, src/server/pipeline/scores.ts
recordOutcomes).

What a day holds (decided once, used by all three features):
- recovery, hrv_z: recovery_score.recovery_from_history for the day, the value the Recovery screen's trend charts
  for a past day (no sleep context, historical estimate); hrv_z is its uncapped HRV z (components.z_hrv_raw).
- hrv, rhr: the day's Fitbit daily values, filtered as the Recovery screen filters them.
- strain: the day's finalized strain_days value (0-21). Strain is never computed here: a day without a finalized
  strain row waits for one, and after STRAIN_SETTLE_DAYS (raw heart rate is compacted by then, so the row can no
  longer be finalized) is finalized with no strain.
- sleep_hours: main sleep + the day's naps (pulse); sleep_need_hours: pulse's need for that night
  (pulse_days.read_sleep_nights + pulse_scoring.sleep_debt, as the Sleep screen); sleep_perf: hours vs. needed,
  min(100, 100 x main asleep / need), the Sleep screen's "Hours vs. needed" row.
- sleep_consistency: pulse's Sleep Regularity Index display value (pulse_days).
Age comes from the stored birth date only (never a request header), so a stored row never depends on the device.

Rules, following strain_days.py and pulse_days.py:
- A past day is finalized once and never recomputed. It is final when its pulse_days row is final (heart rate,
  steps, exercise and sleep synced past it, in the user's stored zone), the daily HRV and resting-HR jobs are synced
  READY_LAG_S past its end, and its strain is settled (above).
- Today and unfinalized days are computed on read and kept RECENT_SECONDS in process.
- Only the last HISTORY_DAYS days are kept: enough for 90 days of journal impact and six months of reports.
"""
from __future__ import annotations

import asyncio
import json
import time as _time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from typing import Optional

VERSION = 'outcome-days-v1'
HISTORY_DAYS = 200
STRAIN_SETTLE_DAYS = 32
READY_LAG_S = 18 * 3600
RECENT_SECONDS = 60
VITAL_JOBS = ('daily-heart-rate-variability', 'daily-resting-heart-rate')
FIELDS = ('recovery', 'hrv', 'hrv_z', 'rhr', 'strain', 'sleep_hours', 'sleep_need_hours', 'sleep_perf',
          'sleep_consistency')

_recent: OrderedDict = OrderedDict()
_locks: dict = {}


@dataclass
class Outcome:
    day: date
    recovery: Optional[float] = None
    hrv: Optional[float] = None
    hrv_z: Optional[float] = None
    rhr: Optional[float] = None
    strain: Optional[float] = None
    sleep_hours: Optional[float] = None
    sleep_need_hours: Optional[float] = None
    sleep_perf: Optional[float] = None
    sleep_consistency: Optional[float] = None
    finalized: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


def forget_recent(user_id: int) -> None:
    for key in [k for k in list(_recent) if k[0] == user_id]:
        _recent.pop(key, None)


def _end(day: date, tz) -> float:
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).timestamp()


# --- SQL ---------------------------------------------------------------------------------------------

def read_rows(conn, user_id: int, start: date, end: date) -> dict[date, Outcome]:
    rows = conn.execute(f'SELECT day, {", ".join(FIELDS)} FROM outcome_days WHERE user_id = %s AND day >= %s '
                        'AND day <= %s', (user_id, start, end)).fetchall()
    return {r[0]: Outcome(r[0], *r[1:], finalized=True) for r in rows}


def finalize(conn, user_id: int, rows: list[Outcome], params: dict) -> None:
    """Writes the rows; an existing row is kept (finalize-once)."""
    with conn.transaction():
        for o in rows:
            conn.execute(f'INSERT INTO outcome_days (user_id, day, {", ".join(FIELDS)}, params) '
                         f'VALUES (%s, %s, {", ".join(["%s"] * len(FIELDS))}, %s::jsonb) '
                         'ON CONFLICT (user_id, day) DO NOTHING',
                         (user_id, o.day, *(getattr(o, f) for f in FIELDS), json.dumps(params)))


def _inputs(conn, user_id: int, today: date, first: date):
    """Stored rows, strain rows, sync marks, birth date and sleep nights in one connection."""
    import pulse_days
    import strain_days
    import user_profile
    stored = read_rows(conn, user_id, first, today)
    strain = strain_days.read_finalized(conn, user_id, first, today)
    marks = dict(conn.execute('SELECT data_type, synced_through FROM sync_state WHERE user_id = %s '
                              'AND data_type = ANY(%s)', (user_id, list(VITAL_JOBS))).fetchall())
    profile = user_profile.profile(conn, user_id, today)
    nights = pulse_days.read_sleep_nights(conn, user_id, today, (today - first).days + 40)
    return stored, strain, marks, profile, nights


def age_on(profile: Optional[dict], day: date) -> Optional[int]:
    """The adult age (18-100) on `day` from the stored profile, as the endpoints' _client_age reads it."""
    import user_profile
    if not profile:
        return None
    age = user_profile.age_on(profile['birth_date'], day) if profile.get('birth_date') else profile.get('age_years')
    return age if age is not None and 18 <= age <= 100 else None


# --- Computing ----------------------------------------------------------------------------------------

def compute_day(day: date, history: dict, seed, age: Optional[int], strain_row: Optional[dict], nights: list,
                sri: Optional[float]) -> Outcome:
    import pulse_scoring as ps
    from recovery_score import recovery_from_history
    from validity import valid_metric
    estimate = recovery_from_history(history, day, age=age, seed=seed)
    key = day.isoformat()

    def vital(metric):
        value = next((p['value'] for p in history.get(metric, []) if p['date'] == key), None)
        return value if value is not None and valid_metric(metric, value, age) else None
    debt = ps.sleep_debt(nights, day, age)
    night = next((n for n in nights if n.day == day), None)
    main = night.main_asleep_min if night else None
    strain = strain_row.get('strain') if strain_row else None
    return Outcome(
        day=day,
        recovery=estimate.percent,
        hrv=vital('hrv'),
        hrv_z=(estimate.components or {}).get('z_hrv_raw'),
        rhr=vital('rhr'),
        strain=strain,
        sleep_hours=(main + night.nap_asleep_min) / 60 if main is not None else None,
        sleep_need_hours=debt.need_hours,
        sleep_perf=min(100.0, 100 * main / (debt.need_hours * 60)) if main is not None and debt.need_hours > 0 else None,
        sleep_consistency=None if sri is None else ps.sri_display(sri),
    )


async def load(client, tz, today: date, now: Optional[float] = None) -> dict[date, Outcome]:
    """Outcomes from the first heart-rate day (at most HISTORY_DAYS back) through `today`; see the module rules."""
    import baseline_seed
    import pulse_days
    from pg_source import connection
    from recovery_analytics import VITALS
    from recovery_score import baseline_bounds
    user = client.user_id
    now = _time.time() if now is None else now
    lock = _locks.setdefault((asyncio.get_running_loop(), user), asyncio.Lock())
    async with lock:
        days = await pulse_days.load(client, tz, today, now)
        if not days:
            return {}
        first = max(min(days), today - timedelta(days=HISTORY_DAYS))

        def read():
            with connection() as conn:
                return _inputs(conn, user, today, first)
        stored, strain, marks, profile, nights = await asyncio.to_thread(read)
        out = dict(stored)
        all_days = [first + timedelta(days=i) for i in range((today - first).days + 1)]
        missing = [d for d in all_days if d not in out]
        if not missing:
            return out
        cached = _recent.get((user, str(tz), today))
        if cached and cached[0] > _time.monotonic() and all(d in cached[1] for d in missing):
            out.update({d: cached[1][d] for d in missing})
            return out
        history = await client.get_health_history(baseline_bounds(missing[0])[0], today, VITALS)

        def seed_of():
            with connection() as conn:
                return baseline_seed.load(conn, user)
        seed = await asyncio.to_thread(seed_of)
        vitals_through = (min(m.timestamp() for m in (marks.get(k) for k in VITAL_JOBS))
                          if all(marks.get(k) is not None for k in VITAL_JOBS) else None)
        ready, computed = [], {}
        for day in missing:
            pd = days.get(day)
            o = compute_day(day, history, seed, age_on(profile, day), strain.get(day), nights,
                            pd.sri if pd else None)
            settled = day in strain or (today - day).days > STRAIN_SETTLE_DAYS
            if (day < today and pd is not None and pd.finalized and settled and vitals_through is not None
                    and vitals_through >= _end(day, tz) + READY_LAG_S):
                o.finalized = True
                ready.append(o)
            else:
                computed[day] = o
            out[day] = o
        if ready:
            params = {'version': VERSION, 'time_zone': str(tz), 'birth_date': (profile or {}).get('birth_date')}

            def write():
                with connection() as conn:
                    finalize(conn, user, ready, params)
            await asyncio.to_thread(write)
        _recent[(user, str(tz), today)] = (_time.monotonic() + RECENT_SECONDS, computed)
        while len(_recent) > 1024:
            _recent.popitem(last=False)
        return out


def report_rows(outcomes: dict[date, Outcome]) -> list[dict]:
    """pulse ReportDay rows: each day with its ACWR over the Strain of every day up to it (readiness.ts)."""
    from pulse_features import acwr
    rows, efforts = [], []
    for day in sorted(outcomes):
        o = outcomes[day]
        efforts.append(o.strain)
        rows.append({'day': day, 'recovery': o.recovery, 'strain': o.strain, 'sleep_perf': o.sleep_perf,
                     'sleep_hours': o.sleep_hours, 'hrv': o.hrv, 'rhr': o.rhr, 'acwr': acwr(efforts),
                     'sleep_consistency': o.sleep_consistency})
    return rows


def impact_outcomes(outcomes: dict[date, Outcome]) -> list[dict]:
    """pulse OutcomeDay rows for journal impact."""
    return [{'day': d, 'recovery': o.recovery, 'hrv_z': o.hrv_z, 'sleep_perf': o.sleep_perf}
            for d, o in sorted(outcomes.items())]
