"""Weekly Health Age snapshots on Postgres (health_age_weeks, 0005). The model is health_age.py.

Rules, following strain_days.py:
- One snapshot per Sunday, from the 90 days ending the Saturday before, in the user's stored time zone. The latest
  Sunday is taken from the server clock in that zone (never the request's X-User-Date).
- A Sunday is finalized once and never recomputed, and only when its window's inputs are in storage: the daily
  steps, sleep, daily resting HR and Active Zone Minutes (or heart-rate-zone) sync jobs have finished their first
  backfill and are synced READY_LAG_S past that Sunday's local midnight.
- The first request computes the 26 Sundays of the history from one range read (about 272 days of daily rows) and
  stores every finalizable one; later requests read stored rows and compute only Sundays not yet finalizable.
- No birth date is needed to store a snapshot: it holds Delta, and Health Age is applied on read.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from typing import Optional
from zoneinfo import ZoneInfo

import health_age as ha

READY_LAG_S = 12 * 3600
REQUIRED_JOBS = ('steps-daily', 'sleep', 'daily-resting-heart-rate')
AZM_JOBS = ('active-zone-minutes', 'time-in-heart-rate-zone')
LB_PER_KG = 2.20462


def now() -> datetime:
    """The server clock (tests replace it)."""
    return datetime.now(timezone.utc)


def read_days(conn, user_id: int, start: date, end: date) -> dict[date, ha.DayInput]:
    """Per-day inputs: daily steps, Fitbit's daily resting HR, the longest main sleep (minutes asleep and midpoint
    in its own offset), Active Zone Minutes, and 2 x vigorous+peak heart-rate-zone minutes as the AZM fallback."""
    metrics = {d: (steps, rhr, vp) for d, steps, rhr, vp in conn.execute(
        'SELECT day, steps, google_rhr_bpm, vigorous_peak_min FROM daily_metrics '
        'WHERE user_id = %s AND day >= %s AND day <= %s', (user_id, start, end)).fetchall()}
    azm = {date.fromisoformat(d): v for d, v in conn.execute(
        "SELECT day, value FROM daily_values WHERE user_id = %s AND key = 'azm' AND day >= %s AND day <= %s",
        (user_id, start.isoformat(), end.isoformat())).fetchall()}
    sleeps = {}
    for d, asleep, start_at, end_at, offset in conn.execute(
            'SELECT DISTINCT ON (day) day, asleep_min, start_at, end_at, end_offset_min FROM sleep_sessions '
            'WHERE user_id = %s AND is_main AND day >= %s AND day <= %s ORDER BY day, (end_at - start_at) DESC, id',
            (user_id, start, end)).fetchall():
        middle = start_at + (end_at - start_at) / 2
        wall = middle.astimezone(timezone(timedelta(minutes=offset or 0)))
        # Minutes after the previous local noon: a 23:55 and a 00:05 midpoint are 10 minutes apart, not 1430.
        sleeps[d] = (asleep, (wall.hour * 60 + wall.minute + wall.second / 60 - 720) % 1440)
    out = {}
    for d in set(metrics) | set(azm) | set(sleeps):
        steps, rhr, vp = metrics.get(d, (None, None, None))
        asleep, midpoint = sleeps.get(d, (None, None))
        # Google's LIGHT and MODERATE zones are stored together (about 1,400 min a day on a real account), so only
        # vigorous + peak count, double as in AZM: a lower bound.
        zone = None if vp is None else 2 * vp
        out[d] = ha.DayInput(d, steps, asleep, rhr, azm.get(d), zone, midpoint)
    return out


def stored_zone(conn, user_id: int) -> str:
    from sync.worker import user_time_zone
    return user_time_zone(conn, user_id)


def synced_through(conn, user_id: int) -> Optional[float]:
    """The instant (unix s) up to which every Health Age input is stored, or None."""
    rows = {kind: (through, done, total) for kind, through, done, total in conn.execute(
        'SELECT data_type, synced_through, backfill_days_done, backfill_days_total FROM sync_state '
        'WHERE user_id = %s AND data_type = ANY(%s)', (user_id, list(REQUIRED_JOBS + AZM_JOBS))).fetchall()}

    def through(kind):
        row = rows.get(kind)
        if row is None or row[0] is None or row[1] is None or row[2] is None or row[1] < row[2]:
            return None
        return row[0].timestamp()
    required = [through(kind) for kind in REQUIRED_JOBS]
    azm = [t for t in (through(kind) for kind in AZM_JOBS) if t is not None]
    if any(t is None for t in required) or not azm:
        return None
    return min(min(required), max(azm))


def read_snapshots(conn, user_id: int, first: date, last: date) -> dict[date, dict]:
    return {week: result for week, result in conn.execute(
        'SELECT week, result FROM health_age_weeks WHERE user_id = %s AND week >= %s AND week <= %s',
        (user_id, first, last)).fetchall()}


def finalize(conn, user_id: int, snapshots: dict[date, dict], params: dict) -> None:
    """Writes the snapshots; an existing row is kept (finalize-once)."""
    with conn.transaction():
        for week, snap in snapshots.items():
            conn.execute(
                'INSERT INTO health_age_weeks (user_id, week, state, valid_weeks, delta_years, result, params) '
                'VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb) ON CONFLICT (user_id, week) DO NOTHING',
                (user_id, week, snap['state'], snap['valid_weeks'], snap['delta_years'],
                 json.dumps(snap, allow_nan=False), json.dumps(params)))


def read_vo2(conn, user_id: int, start: date, end: date) -> dict[date, float]:
    """Fitbit's daily VO2 max estimate (daily_metrics.vo2max_daily) by day."""
    return {d: float(v) for d, v in conn.execute(
        'SELECT day, vo2max_daily FROM daily_metrics WHERE user_id = %s AND day >= %s AND day <= %s '
        'AND vo2max_daily IS NOT NULL', (user_id, start, end)).fetchall()}


def evaluate_weeks(conn, user_id: int, days: dict[date, ha.DayInput], sundays: list[date],
                   today: date) -> tuple[dict[date, dict], dict]:
    """ha.evaluate for each Sunday, with the optional VO2 max domain (Phase 6) when the body profile has sex and
    weight and the profile a birth date: the window's mean Fitbit daily VO2 max estimate (a Fitbit estimate, not the
    paper's measured run VO2 max), the age on that Sunday, and the weight in lb. Returns the snapshots and the VO2
    inputs for the finalized rows' params."""
    import user_profile
    body = user_profile.body(conn, user_id)
    born = birth_date(conn, user_id, today)
    if body['sex'] is None or body['weight_kg'] is None or born is None:
        out = ha.evaluate_range(days, sundays)
        if born is None and body['sex'] is not None and body['weight_kg'] is not None:
            for snap in out.values():
                for domain in snap['domains']:
                    if domain['key'] == 'vo2':
                        domain['note'] = 'Not included: needs your date of birth'
        return out, {}
    female, weight_lb = body['sex'] == 'female', body['weight_kg'] * LB_PER_KG
    vo2 = read_vo2(conn, user_id, ha.window(sundays[0])[0], ha.window(sundays[-1])[1])
    out = {}
    for sunday in sundays:
        start, end = ha.window(sunday)
        values = [v for d, v in sorted(vo2.items()) if start <= d <= end]
        mean_vo2 = None
        if values:
            total = 0.0
            for v in values:
                total += v
            mean_vo2 = total / len(values)
        snap = ha.evaluate(days, sunday, vo2=None if mean_vo2 is None else (mean_vo2, female, weight_lb),
                           age=user_profile.age_on(born, sunday))
        if mean_vo2 is None:
            for domain in snap['domains']:
                if domain['key'] == 'vo2':
                    domain['note'] = 'Not included: no Fitbit VO2 max estimate in the window'
        out[sunday] = snap
    return out, {'vo2': {'source': 'fitbit_daily_estimate', 'sex': body['sex'], 'weight_kg': body['weight_kg'],
                         'birth_date': born.isoformat()}}


def load(conn, user_id: int, now: datetime) -> tuple[dict[date, dict], date, date, set]:
    """(snapshots of the 26 Sundays, latest Sunday, today, finalized Sundays) in the user's stored zone."""
    zone_name = stored_zone(conn, user_id)
    tz = ZoneInfo(zone_name)
    today = now.astimezone(tz).date()
    latest = ha.last_sunday(today)
    sundays = ha.history_sundays(latest)
    snapshots = read_snapshots(conn, user_id, sundays[0], latest)
    finalized = set(snapshots)
    missing = [s for s in sundays if s not in snapshots]
    if missing:
        days = read_days(conn, user_id, ha.window(missing[0])[0], ha.window(missing[-1])[1])
        computed, vo2_params = evaluate_weeks(conn, user_id, days, missing, today)
        through = synced_through(conn, user_id)
        ready = {} if through is None else {
            s: snap for s, snap in computed.items()
            if datetime.combine(s, datetime.min.time(), tzinfo=tz).timestamp() + READY_LAG_S <= min(through, now.timestamp())}
        if ready:
            finalize(conn, user_id, ready, {'version': ha.VERSION, 'time_zone': zone_name, **vo2_params})
            finalized |= set(ready)
        snapshots.update(computed)
    return snapshots, latest, today, finalized


def birth_date(conn, user_id: int, today: date) -> Optional[date]:
    import user_profile
    profile = user_profile.profile(conn, user_id, today)
    return date.fromisoformat(profile['birth_date']) if profile and profile.get('birth_date') else None


def response(conn, user_id: int, now: datetime, week: Optional[date] = None) -> dict:
    snapshots, latest, today, finalized = load(conn, user_id, now)
    return ha.present(snapshots, latest, today, birth_date(conn, user_id, today), is_mock=False, finalized=finalized,
                      shown=week)
