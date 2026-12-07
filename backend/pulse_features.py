"""Pure ports of pulse's Phase 6 algorithms: Sleep Planner, weekly and monthly reports, journal impact, Recovery
forecast, Energy Bank and fitness level.

Ported from pulse (https://github.com/adityaongit/pulse, PolyForm Noncommercial 1.0.0), logic and constants
unchanged; each section names its source file. Times are unix seconds, days are `date`s. JavaScript arithmetic is
reproduced where it matters: Math.round is `js_round` (half up), sums run left to right (Python 3.12's sum() of
floats is compensated, JavaScript's reduce is not), and the seeded PRNG wraps to 32 bits as Math.imul does.
Keys are snake_case (pulse's camelCase JSON fields renamed one to one).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional, Sequence

from pulse_scoring import js_round

STRAIN_SCALE_MAX = 21.0  # pulse src/core/scoring/strain.ts strainScaleMax
MAX_STRAIN = 100.0       # maxStrain (Effort 0-100)


def to_strain_scale(effort: float) -> float:
    """pulse strain.ts toStrainScale: Effort 0-100 -> 0-21."""
    return (effort * STRAIN_SCALE_MAX) / MAX_STRAIN


def effort_from_strain_scale(value: float) -> float:
    """pulse strain.ts effortFromStrainScale: 0-21 -> Effort 0-100."""
    return value * (MAX_STRAIN / STRAIN_SCALE_MAX)


def _sum(xs) -> float:
    total = 0.0
    for x in xs:
        total += x
    return total


def mean(values: Sequence[float]) -> float:
    """pulse src/core/scoring/forecast.ts mean: 0 for an empty list."""
    return 0.0 if len(values) == 0 else _sum(values) / len(values)


def mean_of(xs) -> Optional[float]:
    """pulse src/server/pipeline/scores.ts meanOf: the mean of the non-null values, else None."""
    v = [x for x in xs if x is not None]
    return _sum(v) / len(v) if v else None


def percentile(sorted_values: Sequence[float], pct: float) -> float:
    """pulse strain.ts percentile (linear between ranks)."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_values[0]
    position = (pct / 100.0) * (n - 1)
    lower = math.floor(position)
    upper = min(lower + 1, n - 1)
    return sorted_values[lower] + (position - lower) * (sorted_values[upper] - sorted_values[lower])


def is_weekend_day(day: date) -> bool:
    return day.weekday() >= 5


def _median(xs: Sequence[float]) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    mid = len(s) >> 1
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


# ── Sleep Planner ─────────────────────────────────────────────────────────────
# Ported from pulse src/core/algorithms/sleepPlanner.ts.

PLANNER_HOURS_PER_STRAIN_POINT = 0.05
PLANNER_DEBT_REPAY_SHARE = 0.2
PLANNER_WINDOW_NIGHTS = 14
PLANNER_DEFAULT_EFFICIENCY = 0.9
PLANNER_SHARES = (1, 0.85, 0.7)
PLANNER_MIN_NIGHTS = 7  # pulse scores.ts minNeedNights: fewer wake nights is "calibrating"


@dataclass(frozen=True)
class WakeNight:
    day: date                     # the wake day
    wake_min: float               # local wake time, minutes after midnight
    efficiency: Optional[float]   # asleep / in bed, 0-1


def sleep_plan(*, baseline_need_hours: float, effort: Optional[float], mean_effort_28: Optional[float], debt_min: float,
               nap_min: float, nights: Sequence[WakeNight], wake_day: date) -> dict:
    """pulse sleepPlan. Efforts are 0-100; bedtime_min is minutes from the wake day's local midnight (negative is
    the evening before)."""
    strain_above = (max(0.0, to_strain_scale(effort) - to_strain_scale(mean_effort_28))
                    if effort is not None and mean_effort_28 is not None else 0.0)
    parts = {
        'baseline_min': baseline_need_hours * 60,
        'strain_min': strain_above * PLANNER_HOURS_PER_STRAIN_POINT * 60,
        'debt_min': max(0.0, debt_min) * PLANNER_DEBT_REPAY_SHARE,
        'nap_min': max(0.0, nap_min),
    }
    need_min = max(0.0, parts['baseline_min'] + parts['strain_min'] + parts['debt_min'] - parts['nap_min'])
    recent = list(nights)[-PLANNER_WINDOW_NIGHTS:]
    weekend = is_weekend_day(wake_day)
    same_kind = [n for n in recent if is_weekend_day(n.day) == weekend]
    wake_min = _median([n.wake_min for n in (same_kind or recent)])
    efficiency = _median([n.efficiency for n in recent if n.efficiency is not None and n.efficiency > 0])
    if efficiency is None:
        efficiency = PLANNER_DEFAULT_EFFICIENCY
    plans = [] if wake_min is None else [
        {'share': share, 'sleep_min': share * need_min, 'in_bed_min': share * need_min / efficiency,
         'bedtime_min': wake_min - share * need_min / efficiency} for share in PLANNER_SHARES]
    return {'need_min': need_min, 'parts': parts, 'wake_min': wake_min, 'weekend': weekend,
            'efficiency': efficiency, 'plans': plans}


# ── Recovery forecast ─────────────────────────────────────────────────────────
# Ported from pulse src/core/scoring/forecast.ts (itself a port of RecoveryForecast.kt).

FC_BASELINE_WINDOW = 14
FC_MIN_BASELINE_NIGHTS = 5
FC_EFFORT_WINDOW = 14
FC_STRAIN_WEIGHT = 9.0
FC_EFFORT_SPREAD = 12.0
FC_STRAIN_ADJ_CAP = 12.0
FC_SLEEP_WEIGHT = 14.0
FC_SLEEP_OVER_CAP = 0.25
FC_REVERSION_WEIGHT = 1.0
FC_REVERSION_ADJ_CAP = 8.0
FC_MIN_BAND_POINTS = 8.0
FC_THIN_BAND_POINTS = 6.0
FC_TRUSTED_NIGHTS = 10
FC_SOLID_NEED_NIGHTS = 7
FC_DEFAULT_NEED_HOURS = 8.0
FC_MIN_SCORED_DAYS = 14  # pulse scores.ts forecastOf: f.recoveries.length >= 14


def sample_sd(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    m = mean(values)
    ss = 0.0
    for v in values:
        ss += (v - m) * (v - m)
    return math.sqrt(ss / (n - 1))


def least_squares_slope(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2.0
    mean_y = mean(values)
    num = den = 0.0
    for i, v in enumerate(values):
        num += (i - mean_x) * (v - mean_y)
        den += (i - mean_x) * (i - mean_x)
    return 0.0 if den == 0.0 else num / den


def clamp(x: float, lo: float, hi: float) -> float:
    """Returns x itself at an inclusive bound (keeps its signed zero)."""
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


def forecast(*, recent_charge: Sequence[float], today_effort: Optional[float], planned_sleep_hours: float,
             recent_effort: Sequence[float] = (), need_hours: Optional[float] = None,
             need_nights: int = 0) -> Optional[dict]:
    """pulse forecast: tomorrow-morning Recovery from the recent Recovery mean plus three nudges; None until
    FC_MIN_BASELINE_NIGHTS values."""
    charge_window = list(recent_charge)[-FC_BASELINE_WINDOW:]
    nights = len(charge_window)
    if nights < FC_MIN_BASELINE_NIGHTS:
        return None
    center = mean(charge_window)
    sd = sample_sd(charge_window)
    slope = least_squares_slope(charge_window)
    strain_adj = 0.0
    if today_effort is not None and len(recent_effort) > 0:
        excess = (today_effort - mean(list(recent_effort)[-FC_EFFORT_WINDOW:])) / FC_EFFORT_SPREAD
        strain_adj = clamp(-FC_STRAIN_WEIGHT * excess, -FC_STRAIN_ADJ_CAP, FC_STRAIN_ADJ_CAP)
    need = max(need_hours if need_hours is not None else FC_DEFAULT_NEED_HOURS, 0.1)
    sleep = max(planned_sleep_hours, 0.0)
    sleep_adj = FC_SLEEP_WEIGHT * clamp(sleep / need - 1.0, -1.0, FC_SLEEP_OVER_CAP)
    reversion_adj = clamp(-FC_REVERSION_WEIGHT * slope, -FC_REVERSION_ADJ_CAP, FC_REVERSION_ADJ_CAP)
    charge = js_round(clamp(center + strain_adj + sleep_adj + reversion_adj, 0.0, 100.0))
    band = max(sd, FC_MIN_BAND_POINTS)
    if nights < FC_TRUSTED_NIGHTS:
        band += FC_THIN_BAND_POINTS
    band = js_round(band)
    return {'charge': charge, 'band': band, 'low': max(0.0, charge - band), 'high': min(100.0, charge + band),
            'baseline': center, 'planned_sleep_hours': sleep, 'need_hours': need, 'nights': nights,
            'confidence': 'solid' if nights >= FC_TRUSTED_NIGHTS and need_nights >= FC_SOLID_NEED_NIGHTS else 'building'}


# ── Journal impact ────────────────────────────────────────────────────────────
# Ported from pulse src/core/algorithms/journalImpact.ts; behaviours from src/server/journalTags.ts and
# src/lib/behaviors.ts.

IMPACT_WINDOW_DAYS = 90
IMPACT_MIN_DAYS = 5
IMPACT_RESAMPLES = 1000
IMPACT_CI_LEVEL = 0.9
IMPACT_METRICS = ('recovery', 'hrv_z', 'sleep_perf')

# The journal's default behaviours (pulse DEFAULT_JOURNAL_TAGS), with the catalogue's question and section.
DEFAULT_BEHAVIOURS = (
    {'tag': 'alcohol', 'label': 'Alcohol', 'question': 'Had any alcohol?', 'section': 'nighttime'},
    {'tag': 'late_caffeine', 'label': 'Late caffeine', 'question': 'Had caffeine after 2 PM?', 'section': 'daytime'},
    {'tag': 'late_meal', 'label': 'Late meal', 'question': 'Ate within two hours of bed?', 'section': 'nighttime'},
    {'tag': 'screen_in_bed', 'label': 'Screen in bed', 'question': 'Used a screen in bed?', 'section': 'nighttime'},
    {'tag': 'meditation', 'label': 'Meditation', 'question': 'Meditated?', 'section': 'daytime'},
    {'tag': 'stretching', 'label': 'Stretching', 'question': 'Stretched?', 'section': 'daytime'},
    {'tag': 'sauna', 'label': 'Sauna', 'question': 'Used a sauna?', 'section': 'daytime'},
    {'tag': 'travel', 'label': 'Travel', 'question': 'Travelled today?', 'section': 'status'},
    {'tag': 'illness', 'label': 'Illness', 'question': 'Feeling sick or ill?', 'section': 'status'},
)
BEHAVIOUR_LABELS = {b['tag']: b['label'] for b in DEFAULT_BEHAVIOURS}

_MASK = 0xFFFFFFFF


def _imul(a: int, b: int) -> int:
    return (a * b) & _MASK


def mulberry32(seed: int):
    """pulse's seeded PRNG (mulberry32), on 32-bit patterns exactly as JavaScript's |0, >>> and Math.imul."""
    a = seed & _MASK

    def nxt() -> float:
        nonlocal a
        a = (a + 0x6D2B79F5) & _MASK
        t = _imul(a ^ (a >> 15), 1 | a)
        t = ((t + _imul(t ^ (t >> 7), 61 | t)) & _MASK) ^ t
        return ((t ^ (t >> 14)) & _MASK) / 4294967296
    return nxt


def fnv_hash(s: str) -> int:
    """FNV-1a over UTF-16 code units (JavaScript charCodeAt)."""
    h = 0x811C9DC5
    data = s.encode('utf-16-le')
    for i in range(0, len(data), 2):
        h = _imul(h ^ (data[i] | data[i + 1] << 8), 0x01000193)
    return h


def _bootstrap_ci(yes: list, no: list, key: str) -> tuple[float, float]:
    nxt = mulberry32(fnv_hash(key))

    def resample_mean(xs):
        s = 0.0
        for _ in range(len(xs)):
            s += xs[math.floor(nxt() * len(xs))]
        return s / len(xs)
    diffs = sorted(resample_mean(yes) - resample_mean(no) for _ in range(IMPACT_RESAMPLES))
    tail = ((1 - IMPACT_CI_LEVEL) / 2) * 100
    return percentile(diffs, tail), percentile(diffs, 100 - tail)


def _effect(yes: list, no: list, key: str) -> dict:
    n = {'n_yes': len(yes), 'n_no': len(no)}
    if len(yes) < IMPACT_MIN_DAYS or len(no) < IMPACT_MIN_DAYS:
        return {**n, 'delta': None, 'ci_low': None, 'ci_high': None, 'label': 'not_enough_data'}
    ci_low, ci_high = _bootstrap_ci(yes, no, key)
    label = 'positive' if ci_low > 0 else 'negative' if ci_high < 0 else 'no_clear_effect'
    return {**n, 'delta': mean(yes) - mean(no), 'ci_low': ci_low, 'ci_high': ci_high, 'label': label}


def journal_impact(entries: Sequence[dict], outcomes: Sequence[dict], as_of: date) -> list[dict]:
    """pulse journalImpact. `entries`: {'day', 'tags': {tag: bool | number}}; `outcomes`: {'day', 'recovery',
    'hrv_z', 'sleep_perf'}. Each tag answered in [as_of - 90, as_of) against the next day's outcomes."""
    start = as_of - timedelta(days=IMPACT_WINDOW_DAYS)
    by_day = {o['day']: o for o in outcomes}
    arms: dict[str, dict] = {}
    for e in sorted(entries, key=lambda e: e['day']):
        if e['day'] < start or e['day'] >= as_of:
            continue
        nxt = by_day.get(e['day'] + timedelta(days=1))
        for tag, v in e['tags'].items():
            a = arms.setdefault(tag, {'yes': [], 'no': []})
            (a['yes'] if float(v) > 0 else a['no']).append(nxt)

    def values(days, m):
        return [d[m] for d in days if d is not None and d.get(m) is not None]
    result = []
    for tag, arm in arms.items():
        enough = len(arm['yes']) >= IMPACT_MIN_DAYS and len(arm['no']) >= IMPACT_MIN_DAYS
        effects = {m: _effect(values(arm['yes'], m), values(arm['no'], m), f'{tag}:{m}') for m in IMPACT_METRICS}
        result.append({'tag': tag, 'status': 'ok' if enough else 'not_enough_data', 'n_yes': len(arm['yes']),
                       'n_no': len(arm['no']), 'effects': effects})

    def rank(t):
        return (-2 if t['status'] != 'ok' else -1 if t['effects']['recovery']['delta'] is None
                else abs(t['effects']['recovery']['delta']))
    return sorted(result, key=lambda t: (-rank(t), t['tag']))


# ── Weekly and monthly reports ────────────────────────────────────────────────
# Ported from pulse src/core/algorithms/reports.ts, with acwrBand from src/core/scoring/readiness.ts, band from
# recovery.ts, and the ACWR of readiness.ts evaluate (acute 7 / chronic 28 days of Effort, at least 14).

REPORT_METRICS = ('recovery', 'strain', 'sleep_perf', 'sleep_hours', 'hrv', 'rhr')
ACWR_ACUTE, ACWR_CHRONIC, ACWR_MIN_CHRONIC = 7, 28, 14


def recovery_band(score: float) -> str:
    return 'red' if score < 34.0 else 'yellow' if score < 67.0 else 'green'


def acwr_band(ratio: float) -> str:
    if ratio < 0.8:
        return 'LOAD_RAMPING_DOWN'
    if ratio < 1.3:
        return 'LOAD_SWEET_SPOT'
    if ratio < 1.5:
        return 'LOAD_BUILDING_FAST'
    return 'LOAD_SPIKING'


def acwr(efforts: Sequence[Optional[float]]) -> Optional[float]:
    """readiness.ts: mean of the last 7 / mean of the last 28 non-null Efforts (oldest first), from 14 values. The
    ratio is the same on the 0-21 scale."""
    effort = [e for e in efforts if e is not None]
    if len(effort) < ACWR_MIN_CHRONIC:
        return None
    acute, chronic = mean(effort[-ACWR_ACUTE:]), mean(effort[-ACWR_CHRONIC:])
    return acute / chronic if chronic > 0 else None


def iso_week(day: date) -> str:
    """ISO 8601 week, e.g. 2026-W40: the week belongs to the year of its Thursday."""
    thursday = day + timedelta(days=3 - day.weekday())
    week = (thursday - date(thursday.year, 1, 1)).days // 7 + 1
    return f'{thursday.year}-W{week:02d}'


def period_bounds(period: str) -> tuple[date, date]:
    if '-W' in period:
        year, week = int(period[:4]), int(period[6:])
        jan4 = date(year, 1, 4)
        start = jan4 + timedelta(days=(week - 1) * 7 - jan4.weekday())
        return start, start + timedelta(days=6)
    year, month = int(period[:4]), int(period[5:7])
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return date(year, month, 1), nxt - timedelta(days=1)


def period_of(day: date, kind: str) -> str:
    return iso_week(day) if kind == 'week' else f'{day.year}-{day.month:02d}'


def report_periods(rows: Sequence[dict]) -> list[str]:
    days = sorted(r['day'] for r in rows)
    return list(dict.fromkeys(iso_week(d) for d in days)) + list(dict.fromkeys(period_of(d, 'month') for d in days))


def _averages(rows):
    out = {}
    for m in REPORT_METRICS:
        xs = [r[m] for r in rows if r.get(m) is not None]
        out[m] = mean(xs) if xs else None
    return out


def build_report(period: str, rows: Sequence[dict], impacts: Sequence[dict] = ()) -> dict:
    """pulse buildReport. `rows`: {'day', 'recovery', 'strain', 'sleep_perf', 'sleep_hours', 'hrv', 'rhr', 'acwr',
    'sleep_consistency'}, any days; `impacts`: journal_impact as of the period's end."""
    kind = 'week' if 'W' in period else 'month'
    start, end = period_bounds(period)
    srt = sorted(rows, key=lambda r: r['day'])
    cur = [r for r in srt if start <= r['day'] <= end]
    prev_period = period_of(start - timedelta(days=1), kind)
    prev = [r for r in srt if period_of(r['day'], kind) == prev_period]
    avg, prev_avg = _averages(cur), _averages(prev)
    deltas = {m: avg[m] - prev_avg[m] if avg[m] is not None and prev_avg[m] is not None else None
              for m in REPORT_METRICS}
    scored = [r for r in cur if r.get('recovery') is not None]
    bands = {'red': 0, 'yellow': 0, 'green': 0}
    best = worst = None
    for r in scored:
        bands[recovery_band(r['recovery'])] += 1
        if best is None or r['recovery'] > best['recovery']:
            best = r
        if worst is None or r['recovery'] < worst['recovery']:
            worst = r
    last_acwr = next((r['acwr'] for r in reversed(cur) if r.get('acwr') is not None), None)
    consistency = [r['sleep_consistency'] for r in cur if r.get('sleep_consistency') is not None]
    clear = [t for t in impacts if t['effects']['recovery']['label'] in ('positive', 'negative')]
    clear.sort(key=lambda t: -abs(t['effects']['recovery']['delta']))
    return {
        'period': period, 'kind': kind, 'start': start.isoformat(), 'end': end.isoformat(),
        'partial': not srt or start < srt[0]['day'] or end > srt[-1]['day'],
        'days': len(cur), 'averages': avg, 'deltas': deltas, 'bands': bands,
        'training_balance': None if last_acwr is None else {'acwr': last_acwr, 'status': acwr_band(last_acwr)},
        'sleep_consistency': mean(consistency) if consistency else None,
        'top_impacts': clear[:3],
        'best': best and {'day': best['day'].isoformat(), 'recovery': best['recovery']},
        'worst': worst and {'day': worst['day'].isoformat(), 'recovery': worst['recovery']},
    }


# ── Energy Bank ───────────────────────────────────────────────────────────────
# Ported from pulse src/core/algorithms/energyBank.ts (with zoneWeight from strain.ts and the stress bands of
# src/core/algorithms/stress.ts).

EB_W_RECOVERY, EB_W_SLEEP = 0.6, 0.4
EB_K0, EB_K1, EB_K2, EB_K3, EB_K4 = 0.04, 0.08, 0.08, 0.01, 0.25
EB_EPISODE_GAP_MIN = 5
STRESS_MEDIUM_FROM, STRESS_HIGH_FROM = 1, 2
EDWARDS_ZONES = ((90.0, 5), (80.0, 4), (70.0, 3), (60.0, 2), (50.0, 1))
DEFAULT_RESTING_HR = 60.0  # strain.ts defaultRestingHR


def zone_weight(bpm: float, resting_hr: float, hr_reserve: float) -> int:
    pct = ((bpm - resting_hr) / hr_reserve) * 100.0
    for threshold, weight in EDWARDS_ZONES:
        if pct >= threshold:
            return weight
    return 0


def minute_load(mean_hr: Sequence[Optional[float]], resting_hr: float, max_hr: float) -> list[Optional[int]]:
    return [None if bpm is None else zone_weight(bpm, resting_hr, max_hr - resting_hr) for bpm in mean_hr]


def _clamp(x, lo, hi):
    return min(hi, max(lo, x))


def energy_bank(*, start: float, wake: float, until: float, recovery: float, sleep_performance: float,
                load: Sequence[Optional[float]], stress: Sequence[Optional[float]], naps: Sequence[tuple[float, float]],
                workouts: Sequence[tuple[float, float, str]] = ()) -> dict:
    """pulse energyBank: a 0-100 reserve from wake, per grid minute. naps (start, end); workouts (start, end, label)."""
    n = max(len(load), len(stress))

    def minute_of(ts):
        return _clamp(math.floor((ts - start) / 60), 0, n)

    def in_any(ts, xs):
        return next((x for x in xs if ts < x[1] and ts + 60 > x[0]), None)
    start_level = _clamp(EB_W_RECOVERY * recovery + EB_W_SLEEP * sleep_performance, 0, 100)
    curve: list[Optional[float]] = [None] * n
    opened: dict[str, dict] = {}
    episodes: list[dict] = []

    def drain(label, kind, ts, amount):
        ep = opened.get(label)
        if ep and ts - ep['end'] <= EB_EPISODE_GAP_MIN * 60:
            ep['end'] = ts + 60
            ep['amount'] += amount
            return
        nxt = {'label': label, 'kind': kind, 'start': ts, 'end': ts + 60, 'amount': amount}
        opened[label] = nxt
        episodes.append(nxt)

    level = start_level
    stop = min(n, math.ceil((until - start) / 60))
    for m in range(minute_of(wake), stop):
        ts = start + m * 60
        if in_any(ts, naps):
            level += EB_K4
        else:
            level -= EB_K0
            w = load[m] if m < len(load) and load[m] is not None else 0
            if w > 0:
                workout = in_any(ts, workouts)
                drain(workout[2] if workout else 'Activity', 'workout' if workout else 'activity', ts, EB_K1 * w)
                level -= EB_K1 * w
            s = stress[m] if m < len(stress) else None
            if s is not None and s >= STRESS_HIGH_FROM:
                drain('Stress', 'stress', ts, EB_K2)
                level -= EB_K2
            elif s is not None and s < STRESS_MEDIUM_FROM:
                level += EB_K3
        level = _clamp(level, 0, 100)
        curve[m] = level
    top = sorted(episodes, key=lambda e: -e['amount'])[:3]
    return {'start_level': start_level, 'curve': curve, 'current': level, 'top_drains': top}


# ── Fitness level ─────────────────────────────────────────────────────────────
# Ported from pulse src/core/algorithms/fitnessLevel.ts (FRIEND, Kaminsky et al. 2015, Mayo Clin Proc
# 90(11):1515-1523, Table 2).

FRIEND_PERCENTILES = (5, 10, 25, 50, 75, 90, 95)
FRIEND_TREADMILL = {
    'male': (
        (29.0, 32.1, 40.1, 48.0, 55.2, 61.8, 66.3),
        (27.2, 30.2, 35.9, 42.4, 49.2, 56.5, 59.8),
        (24.2, 26.8, 31.9, 37.8, 45.0, 52.1, 55.6),
        (20.9, 22.8, 27.1, 32.6, 39.7, 45.6, 50.7),
        (17.4, 19.8, 23.7, 28.2, 34.5, 40.3, 43.0),
        (16.3, 17.1, 20.4, 24.4, 30.4, 36.6, 39.7),
    ),
    'female': (
        (21.7, 23.9, 30.5, 37.6, 44.7, 51.3, 56.0),
        (19.0, 20.9, 25.3, 30.2, 36.1, 41.4, 45.8),
        (17.0, 18.8, 22.1, 26.7, 32.4, 38.4, 41.7),
        (16.0, 17.3, 19.9, 23.4, 27.6, 32.0, 35.9),
        (13.4, 14.6, 17.2, 20.0, 23.8, 27.0, 29.4),
        (13.1, 13.6, 15.6, 18.3, 20.8, 23.1, 24.1),
    ),
}
FITNESS_CATEGORY_FLOORS = (('superior', 80), ('excellent', 60), ('good', 40), ('fair', 20))
FITNESS_REFERENCE_PERCENTILE = 75


def piecewise_linear(knots: Sequence[tuple[float, float]], x: float) -> float:
    if x <= knots[0][0]:
        return knots[0][1]
    for i in range(1, len(knots)):
        x1, y1 = knots[i]
        if x <= x1:
            x0, y0 = knots[i - 1]
            return y0 + ((y1 - y0) * (x - x0)) / (x1 - x0)
    return knots[-1][1]


def _decade_row(age: float, sex: str):
    return FRIEND_TREADMILL[sex][min(5, max(0, math.floor(age / 10) - 2))]


def vo2max_percentile(vo2max: float, age: float, sex: str) -> float:
    return piecewise_linear([(v, FRIEND_PERCENTILES[i]) for i, v in enumerate(_decade_row(age, sex))], vo2max)


def fitness_category(pct: float) -> str:
    for name, floor in FITNESS_CATEGORY_FLOORS:
        if pct >= floor:
            return name
    return 'poor'


def fitness_level(vo2max: float, age: float, sex: str) -> dict:
    pct = vo2max_percentile(vo2max, age, sex)
    return {'percentile': pct, 'category': fitness_category(pct)}


def reference_vo2max(age: float, sex: str) -> float:
    col = FRIEND_PERCENTILES.index(FITNESS_REFERENCE_PERCENTILE)
    return piecewise_linear([(25 + 10 * i, row[col]) for i, row in enumerate(FRIEND_TREADMILL[sex])], age)
