"""Today's Phase 6 results for a connected user, and their synthetic demo versions: Sleep Planner, Recovery forecast,
Energy Bank and fitness level. Computed on read (today is never stored); the inputs follow pulse
src/server/pipeline/scores.ts (scorePlanner, forecastOf, scoreEnergyBank, scoreFitness), the models are
pulse_features.py.

Ojas inputs (nothing here changes a score):
- Sleep need and debt: pulse's, as the Sleep screen (pulse_days.sleep_debt). Strain: our Strain (0-21) per day, as
  the Strain screen computes it for the request; pulse's Effort is Strain x 100 / 21 (effortFromStrainScale).
- Recovery: the forecast's series is the Recovery trend (outcome_days for past days) with today's Recovery score
  as shown on the Recovery screen; the Energy Bank starts from that score too.
- Energy Bank sleep performance: hours vs. needed (outcome_days.sleep_perf's definition); heart-rate load uses
  Fitbit's daily resting HR (else pulse's default 60) and the Strain maximum HR (the request's own, else
  208 - 0.7 x age). Shown for today only; past days are not stored or recomputed.
"""
from __future__ import annotations

import math
import random
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

import pulse_features as pf
from pulse_scoring import js_round

MAIN_NIGHTS = 40
FITNESS_RUN_DAYS = 90


def _local_minutes(ts: float, tz) -> float:
    d = datetime.fromtimestamp(ts, tz)
    return d.hour * 60 + d.minute + d.second / 60


def _bounds(day: date, tz) -> tuple[float, float]:
    return (datetime.combine(day, time.min, tzinfo=tz).timestamp(),
            datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).timestamp())


# --- Reads (one connection) ---------------------------------------------------------------------------------

def read_inputs(conn, user_id: int, today: date, tz) -> dict:
    """Main sleeps (pulse nightOf: staged light + deep + REM when stages succeeded, else the session's asleep minutes),
    today's naps and workouts."""
    rows = conn.execute(
        'WITH m AS (SELECT DISTINCT ON (day) id, day, start_at, end_at, stages_status, asleep_min FROM sleep_sessions '
        'WHERE user_id = %s AND is_main AND day <= %s ORDER BY day DESC, (end_at - start_at) DESC, id LIMIT %s) '
        'SELECT m.day, m.start_at, m.end_at, m.stages_status, m.asleep_min, '
        '(SELECT count(*) FROM sleep_segments g WHERE g.user_id = %s AND g.session_id = m.id), '
        "(SELECT sum(extract(epoch FROM g.end_at - g.start_at)) FROM sleep_segments g WHERE g.user_id = %s "
        "AND g.session_id = m.id AND g.stage IN ('light', 'deep', 'rem')) FROM m ORDER BY m.day",
        (user_id, today, MAIN_NIGHTS, user_id, user_id)).fetchall()
    mains = []
    for day, start, end, status, asleep, segments, staged_s in rows:
        minutes = float(staged_s or 0) / 60 if status == 'SUCCEEDED' and segments else float(asleep or 0)
        in_bed = (end - start).total_seconds()
        mains.append({'day': day, 'start': start.timestamp(), 'end': end.timestamp(), 'asleep_min': minutes,
                      'efficiency': min(1.0, minutes * 60 / in_bed) if in_bed > 0 else 0.0})
    naps = [(a.timestamp(), b.timestamp(), float(m or 0)) for a, b, m in conn.execute(
        'SELECT start_at, end_at, asleep_min FROM sleep_sessions WHERE user_id = %s AND NOT is_main AND day = %s '
        'ORDER BY start_at', (user_id, today)).fetchall()]
    lo, hi = _bounds(today, tz)
    workouts = [(a.timestamp(), b.timestamp(), name or 'Workout') for a, b, name in conn.execute(
        'SELECT start_at, end_at, name FROM exercises WHERE user_id = %s AND end_at > to_timestamp(%s) '
        'AND start_at < to_timestamp(%s) ORDER BY start_at', (user_id, lo, hi)).fetchall()]
    return {'mains': mains, 'naps': naps, 'workouts': workouts}


def read_vo2(conn, user_id: int, today: date) -> Optional[dict]:
    """pulse scoreFitness: the latest run VO2 max within 90 days, else the latest daily (Fitbit estimate) value."""
    run = conn.execute('SELECT day, vo2max_run FROM daily_metrics WHERE user_id = %s AND vo2max_run IS NOT NULL '
                       'AND day <= %s AND day >= %s ORDER BY day DESC LIMIT 1',
                       (user_id, today, today - timedelta(days=FITNESS_RUN_DAYS - 1))).fetchone()
    if run:
        return {'vo2max': float(run[1]), 'source': 'run', 'source_day': run[0].isoformat()}
    daily = conn.execute('SELECT day, vo2max_daily FROM daily_metrics WHERE user_id = %s AND vo2max_daily IS NOT NULL '
                         'AND day <= %s ORDER BY day DESC LIMIT 1', (user_id, today)).fetchone()
    return {'vo2max': float(daily[1]), 'source': 'daily', 'source_day': daily[0].isoformat()} if daily else None


def read_resting_hr(conn, user_id: int, day: date) -> Optional[float]:
    """Google's daily resting HR for `day` (pulse scoreEnergyBank's restingHr), else None."""
    row = conn.execute('SELECT google_rhr_bpm FROM daily_metrics WHERE user_id = %s AND day = %s', (user_id, day)).fetchone()
    return float(row[0]) if row and row[0] is not None else None


# --- Pure assembly ----------------------------------------------------------------------------------------------

def efforts(strain_by_day: dict, today: date) -> tuple[Optional[float], Optional[float], list]:
    """(today's Effort, mean Effort of the 28 days before, the prior days' Efforts oldest first)."""
    def effort(day):
        s = strain_by_day.get(day)
        return None if s is None else pf.effort_from_strain_scale(s)
    prior = [effort(today - timedelta(days=i)) for i in range(28, 0, -1)]
    return effort(today), pf.mean_of(prior), prior


def planner(*, mains: list[dict], nap_min: float, tonight_need_hours: float, debt_min: float, strain_by_day: dict,
            today: date, tz) -> dict:
    """pulse scorePlanner for tonight (wake day = tomorrow)."""
    wake_nights = [pf.WakeNight(m['day'], _local_minutes(m['end'], tz), m['efficiency']) for m in mains]
    today_effort, mean28, _ = efforts(strain_by_day, today)
    plan = pf.sleep_plan(baseline_need_hours=tonight_need_hours, effort=today_effort, mean_effort_28=mean28,
                         debt_min=debt_min, nap_min=nap_min, nights=wake_nights, wake_day=today + timedelta(days=1))
    if len(wake_nights) < pf.PLANNER_MIN_NIGHTS:
        return {'state': 'calibrating', 'nights_left': pf.PLANNER_MIN_NIGHTS - len(wake_nights),
                'need_min': plan['need_min'], 'parts': plan['parts']}
    return {'state': 'ready', 'wake_day': (today + timedelta(days=1)).isoformat(),
            'nights': min(len(wake_nights), pf.PLANNER_WINDOW_NIGHTS), **plan}


def forecast(*, past_recoveries: list[float], today_recovery: Optional[float], strain_by_day: dict, today: date,
             need_min: float, tonight_need_hours: float, need_nights: int) -> dict:
    """pulse forecastOf: needs today's Recovery and 14 scored days (today included)."""
    charges = list(past_recoveries) + ([today_recovery] if today_recovery is not None else [])
    if today_recovery is None or len(charges) < pf.FC_MIN_SCORED_DAYS:
        return {'state': 'building', 'scored_days': len(charges), 'required_days': pf.FC_MIN_SCORED_DAYS,
                'reason': 'no_recovery_today' if today_recovery is None else 'not_enough_days'}
    today_effort, _, prior = efforts(strain_by_day, today)
    f = pf.forecast(recent_charge=charges, recent_effort=[e for e in prior if e is not None][-pf.FC_EFFORT_WINDOW:],
                    today_effort=today_effort, planned_sleep_hours=need_min / 60, need_hours=tonight_need_hours,
                    need_nights=need_nights)
    return {'state': 'ready', 'scored_days': len(charges), 'required_days': pf.FC_MIN_SCORED_DAYS,
            'for_day': (today + timedelta(days=1)).isoformat(), **f}


def energy(*, today: date, tz, now: float, recovery: Optional[float], main: Optional[dict], need_hours: float,
           minute_hr: Optional[list], stress_minutes: Optional[list], resting_hr: Optional[float],
           max_hr: Optional[float], naps: list, workouts: list) -> dict:
    """pulse scoreEnergyBank for today (and the charged/drained split pulse stores)."""
    if recovery is None or main is None:
        return {'state': 'unavailable', 'reason': 'no_recovery' if recovery is None else 'no_sleep'}
    start, end = _bounds(today, tz)
    sleep_perf = min(100.0, 100 * main['asleep_min'] / (need_hours * 60)) if need_hours > 0 else main['efficiency'] * 100
    n = round((end - start) / 60)
    hr = (minute_hr or [])[:n] + [None] * max(0, n - len(minute_hr or []))
    stress = (stress_minutes or [])[:n] + [None] * max(0, n - len(stress_minutes or []))
    rhr = resting_hr if resting_hr is not None else pf.DEFAULT_RESTING_HR
    load = pf.minute_load(hr, rhr, max_hr) if max_hr and max_hr > rhr else [None] * n
    last = max((i for i, v in enumerate(hr) if v is not None), default=None)
    until = min(end, now, start + (last + 1) * 60) if last is not None else min(end, now)
    nap_intervals = [(a, b) for a, b, _ in naps if a >= main['end']]
    eb = pf.energy_bank(start=start, wake=main['end'], until=until, recovery=recovery, sleep_performance=sleep_perf,
                        load=load, stress=stress, naps=nap_intervals, workouts=workouts)
    charged = 0.0
    for m, v in enumerate(eb['curve']):
        if v is None:
            continue
        ts = start + m * 60
        if any(ts < b and ts + 60 > a for a, b in nap_intervals):
            charged += pf.EB_K4
        elif stress[m] is not None and stress[m] < pf.STRESS_MEDIUM_FROM:
            charged += pf.EB_K3
    return {'state': 'ready', 'value': eb['current'], 'start_level': eb['start_level'], 'wake': main['end'],
            'until': until, 'start': start, 'charged': charged, 'drained': eb['current'] - eb['start_level'] - charged,
            'top_drains': eb['top_drains'], 'naps': [list(n) for n in nap_intervals],
            'curve': [None if v is None else js_round(v, 1) for v in eb['curve']],
            'inputs': {'recovery': recovery, 'sleep_performance': sleep_perf, 'resting_hr': rhr, 'max_hr': max_hr,
                       'load_available': bool(max_hr and max_hr > rhr)}}


def fitness(vo2: Optional[dict], age: Optional[float], sex: Optional[str]) -> dict:
    """pulse scoreFitness, with Ojas' optional sex from the body profile."""
    if vo2 is None:
        return {'state': 'no_data'}
    if age is None or sex not in ('male', 'female'):
        return {'state': 'needs_profile', **vo2, 'needs': [k for k, v in (('birth_date', age), ('sex', sex)) if v is None]}
    return {'state': 'ready', **vo2, 'age': age, 'sex': sex, **pf.fitness_level(vo2['vo2max'], age, sex),
            'reference_vo2max': pf.reference_vo2max(age, sex), 'estimate': vo2['source'] == 'daily'}


# --- Demo (synthetic, calendar-seeded; nothing read or stored) -------------------------------------------

def _rng(day: date, salt: int) -> random.Random:
    return random.Random(day.toordinal() * 7919 + salt)


def demo_mains(today: date, tz) -> list[dict]:
    out = []
    for i in range(21, -1, -1):
        day = today - timedelta(days=i)
        rng = _rng(day, 11)
        wake = (8 * 60 + 15 if day.weekday() >= 5 else 6 * 60 + 45) + rng.gauss(0, 12)
        asleep = 445 + rng.gauss(0, 30)
        end = datetime.combine(day, time.min, tzinfo=tz).timestamp() + wake * 60
        out.append({'day': day, 'start': end - asleep * 60 / 0.9, 'end': end, 'asleep_min': asleep, 'efficiency': 0.9})
    return out


def demo_strain(today: date) -> dict:
    return {today - timedelta(days=i): max(0.0, 10.5 + 3 * math.sin(i) + _rng(today - timedelta(days=i), 3).gauss(0, 1.5))
            for i in range(0, 35)}


def demo_recoveries(today: date, n: int = 20) -> list[float]:
    return [max(5.0, min(99.0, 62 + 14 * math.sin((today - timedelta(days=i)).toordinal() / 3)
                         + _rng(today - timedelta(days=i), 5).gauss(0, 6))) for i in range(n, 0, -1)]


def demo_planner(today: date, tz) -> dict:
    return {'is_mock': True, **planner(mains=demo_mains(today, tz), nap_min=0, tonight_need_hours=7.9, debt_min=42,
                                       strain_by_day=demo_strain(today), today=today, tz=tz)}


def demo_forecast(today: date, tz) -> dict:
    plan = demo_planner(today, tz)
    return {'is_mock': True, **forecast(past_recoveries=demo_recoveries(today), today_recovery=66.0,
                                        strain_by_day=demo_strain(today), today=today, need_min=plan['need_min'],
                                        tonight_need_hours=7.9, need_nights=21)}


def demo_energy(today: date, tz, now: float) -> dict:
    start, end = _bounds(today, tz)
    now = start + 22 * 3600  # a whole synthetic day, shown as of 10 PM
    rng = _rng(today, 17)
    hr, stress = [], []
    for m in range(round((end - start) / 60)):
        h = m / 60
        workout = 18 <= h < 19
        hr.append(None if h < 7 else 150 + rng.gauss(0, 6) if workout else 70 + rng.gauss(0, 5))
        stress.append(None if h < 7 or workout else 2.3 if 10 <= h < 10.75 else 0.5 if 13 <= h < 14 else 1.3)
    main = {'day': today, 'end': start + 7 * 3600, 'asleep_min': 440, 'efficiency': 0.91}
    return {'is_mock': True, **energy(today=today, tz=tz, now=now, recovery=66.0, main=main, need_hours=7.9,
                                      minute_hr=hr, stress_minutes=stress, resting_hr=56, max_hr=183, naps=[],
                                      workouts=[(start + 18 * 3600, start + 19 * 3600, 'Running')])}


def demo_fitness(age: Optional[float]) -> dict:
    return {'is_mock': True, **fitness({'vo2max': 46.0, 'source': 'daily', 'source_day': None}, age or 35, 'male')}


def demo_outcomes(today: date, days: int = 150):
    """Synthetic outcome rows (outcome_days.Outcome) and journal entries for the reports and journal demos."""
    import outcome_days
    rows, entries = {}, []
    for i in range(days, 0, -1):
        day = today - timedelta(days=i)
        rng = _rng(day, 23)
        alcohol = rng.random() < 0.25
        stretching = rng.random() < 0.5
        prev = _rng(day - timedelta(days=1), 23)
        drank = prev.random() < 0.25
        rows[day] = outcome_days.Outcome(
            day=day, recovery=max(5.0, min(99.0, 64 + 12 * math.sin(day.toordinal() / 4) - (14 if drank else 0) + rng.gauss(0, 7))),
            hrv=48 + rng.gauss(0, 6) - (6 if drank else 0), hrv_z=rng.gauss(0, 0.7) - (0.9 if drank else 0),
            rhr=55 + rng.gauss(0, 2), strain=max(0.0, 10.5 + 3 * math.sin(i / 2) + rng.gauss(0, 2)),
            sleep_hours=7.3 + rng.gauss(0, 0.6), sleep_need_hours=7.9,
            sleep_perf=min(100.0, 88 + rng.gauss(0, 8) - (6 if drank else 0)), sleep_consistency=78 + rng.gauss(0, 6),
            finalized=True)
        if i <= 95:
            entries.append({'day': day, 'tags': {'alcohol': alcohol, 'stretching': stretching, 'late_meal': rng.random() < 0.3,
                                                 'screen_in_bed': rng.random() < 0.6, 'meditation': rng.random() < 0.4}})
    return rows, entries


def strain_max_hr(client_max_hr: Optional[float], age: Optional[float]) -> Optional[float]:
    """Strain's maximum HR (strain.py calculate_strain): the user's own, else 208 - 0.7 x age; none without an age."""
    if age is None:
        return None
    return float(client_max_hr) if client_max_hr else 208 - 0.7 * age


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# --- Connected loads (shared by the routers and the worker's bedtime reminder) ----------------------------------

async def strain_by_day(client, today: date, age, config, now: Optional[datetime] = None) -> dict:
    """Our Strain (0-21) for today and the 28 days before, as the Strain screen computes it for `client`; a day
    without heart-rate coverage has none."""
    from strain_service import load_strain_days
    values, _ = await load_strain_days(client, today - timedelta(days=28), today, now or utc_now(), age, config)
    return {d: v['strain'] for d, v in values.items()
            if v.get('strain') is not None and (v.get('coverage') or 0) > 0}


async def load_planner(client, today: date, tz, age, config, now: Optional[datetime] = None) -> tuple[dict, object, dict]:
    """(tonight's planner, pulse's sleep debt, the stored inputs) for a connected `client`."""
    import pulse_days
    from pg_source import run
    debt = await pulse_days.sleep_debt(client, today, age)
    inputs = await run(read_inputs, client.user_id, today, tz)
    strain = await strain_by_day(client, today, age, config, now)
    plan = planner(mains=inputs['mains'], nap_min=sum(n[2] for n in inputs['naps']),
                   tonight_need_hours=debt.tonight_need_hours, debt_min=debt.debt_min, strain_by_day=strain,
                   today=today, tz=tz)
    return plan, debt, {**inputs, 'strain': strain}
