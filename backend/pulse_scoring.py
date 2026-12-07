"""Pure ports of pulse's sleep debt, Sleep Regularity Index, streaks and Stress Monitor (migration Phase 4).

Ported from pulse (https://github.com/adityaongit/pulse, PolyForm Noncommercial 1.0.0), logic and constants
unchanged; each section names its source file. Times are unix seconds. JavaScript's Math.round (half up) and
Math.trunc are reproduced where pulse uses them; Python's round() (half to even) is never used for a ported value.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional, Sequence


def js_round(x: float, dp: int = 0) -> float:
    """pulse src/server/pipeline/data.ts `round`: Math.round(x * 10^dp) / 10^dp (half rounds up)."""
    scale = 10 ** dp
    return math.floor(x * scale + 0.5) / scale


def _mean(xs) -> Optional[float]:
    total, count = 0.0, 0
    for x in xs:
        if x is None:
            continue
        total += x
        count += 1
    return total / count if count else None


# ── Baselines ─────────────────────────────────────────────────────────────────
# Ported from pulse src/core/scoring/baselines.ts (update, foldHistory, isUsable, sigma), daytime_hr config only.

WINSOR_K = 3.0
HARD_OUTLIER_K = 5.0
MIN_NIGHTS_SEED = 4
MIN_NIGHTS_TRUST = 14
STALE_DAYS = 14
EARLY_ADAPT_NIGHTS = 8
EARLY_HALF_LIFE_B = 3.0
EARLY_SPREAD_INFLATE = 2.5


@dataclass(frozen=True)
class MetricCfg:
    min_val: float
    max_val: float
    floor_spread: float
    half_life_b: float = 14.0
    half_life_s: float = 21.0


DAYTIME_HR_CFG = MetricCfg(35.0, 160.0, 3.0)
HRV_CFG = MetricCfg(5.0, 250.0, 5.0)  # used only by pulse's own fold tests
RESTING_HR_CFG = MetricCfg(30.0, 120.0, 2.0)


@dataclass(frozen=True)
class BaselineState:
    baseline: float
    spread: float
    n_valid: int
    nights_since_update: int
    status: str  # calibrating | provisional | trusted | stale


def is_usable(s: BaselineState) -> bool:
    return s.status in ('provisional', 'trusted')


def is_trusted(s: BaselineState) -> bool:
    return s.status == 'trusted'


def lam(half_life: float) -> float:
    return 1.0 - 0.5 ** (1.0 / half_life)


def compute_status(n_valid: int, nights_since_update: int) -> str:
    if nights_since_update > STALE_DAYS and n_valid >= MIN_NIGHTS_SEED:
        return 'stale'
    if n_valid < MIN_NIGHTS_SEED:
        return 'calibrating'
    if n_valid < MIN_NIGHTS_TRUST:
        return 'provisional'
    return 'trusted'


def _state(baseline, spread, n_valid, since) -> BaselineState:
    return BaselineState(baseline, spread, n_valid, since, compute_status(n_valid, since))


def _in_range(v, cfg: MetricCfg) -> bool:
    return v is not None and cfg.min_val <= v <= cfg.max_val


def update(prev: Optional[BaselineState], value: Optional[float], cfg: MetricCfg,
           reject_hard_outliers: bool = True) -> BaselineState:
    lb, ls = lam(cfg.half_life_b), lam(cfg.half_life_s)
    if prev is None:
        if _in_range(value, cfg):
            return BaselineState(value, cfg.floor_spread, 1, 0, 'calibrating')
        return BaselineState((cfg.min_val + cfg.max_val) / 2.0, cfg.floor_spread, 0, 1, 'calibrating')
    if not _in_range(value, cfg):
        return _state(prev.baseline, prev.spread, prev.n_valid, prev.nights_since_update + 1)
    young = prev.n_valid < EARLY_ADAPT_NIGHTS
    if reject_hard_outliers and prev.n_valid >= MIN_NIGHTS_SEED and not young:
        if abs(value - prev.baseline) > HARD_OUTLIER_K * prev.spread:
            return _state(prev.baseline, prev.spread, prev.n_valid, 0)
    if prev.n_valid == 0:
        return BaselineState(value, cfg.floor_spread, 1, 0, 'calibrating')
    eff_spread = prev.spread * EARLY_SPREAD_INFLATE if young else prev.spread
    eff_lb = lam(EARLY_HALF_LIFE_B) if young else lb
    lo, hi = prev.baseline - WINSOR_K * eff_spread, prev.baseline + WINSOR_K * eff_spread
    clamped = max(lo, min(hi, value))
    new_baseline = eff_lb * clamped + (1.0 - eff_lb) * prev.baseline
    abs_dev = abs(value - new_baseline)  # spread tracks the unclamped value
    new_spread = max(cfg.floor_spread, ls * abs_dev + (1.0 - ls) * prev.spread)
    return _state(new_baseline, new_spread, prev.n_valid + 1, 0)


def fold_history(values: Sequence[Optional[float]], cfg: MetricCfg, reject_hard_outliers: bool = True) -> BaselineState:
    s = None
    for v in values:
        s = update(s, v, cfg, reject_hard_outliers)
    if s is not None:
        return s
    return BaselineState((cfg.min_val + cfg.max_val) / 2.0, cfg.floor_spread, 0, 0, 'calibrating')


def sigma(s: BaselineState) -> float:
    return max(1.253 * s.spread, 1e-9)


def fold_daytime_baseline(aggregates: Sequence[Optional[float]]) -> BaselineState:
    """pulse src/core/scoring/stressBase.ts foldDaytimeBaseline: prior days' aggregates, oldest first."""
    return fold_history(aggregates, DAYTIME_HR_CFG)


# ── Stress Monitor ────────────────────────────────────────────────────────────
# Ported from pulse src/core/algorithms/stress.ts (stress, minuteMeanHr, stressLevel) and
# src/core/scoring/stressBase.ts (quantile, waking hours, P10 aggregate).

STRESS_K = 1.5
STRESS_Z0 = 1.5
STILL_WINDOW_MIN = 2
MEDIUM_FROM = 1.0
HIGH_FROM = 2.0
MIN_HOUR_STILL_MINUTES = 15
FALLBACK_SIGMA_BPM = 15 / 1.96
WAKING_START_HOUR = 6
WAKING_END_HOUR = 22
DAYTIME_HR_AGGREGATE_PERCENTILE = 0.1
# Stage 1 scores against a set centre so every still minute is kept; only the still mask is used.
MASK_BASELINE = BaselineState(0.0, 1.0, 1, 0, 'calibrating')


def quantile(sorted_xs: Sequence[float], q: float) -> float:
    n = len(sorted_xs)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_xs[0]
    pos = q * (n - 1)
    lo = math.trunc(pos)
    hi = min(lo + 1, n - 1)
    return sorted_xs[lo] + (pos - lo) * (sorted_xs[hi] - sorted_xs[lo])


def is_waking_hour_of_day(hour: int) -> bool:
    return WAKING_START_HOUR <= hour < WAKING_END_HOUR


def minute_mean_hr(hr: Sequence[tuple[float, float]], start: float, end: float) -> list[Optional[float]]:
    """Mean HR of each minute [start + 60m, start + 60m + 60); `hr` is (ts, bpm)."""
    n = max(0, int(js_round((end - start) / 60)))
    sums = [0.0] * n
    counts = [0] * n
    for ts, bpm in hr:
        m = math.floor((ts - start) / 60)
        if m < 0 or m >= n:
            continue
        sums[m] += bpm
        counts[m] += 1
    return [sums[m] / counts[m] if counts[m] else None for m in range(n)]


def stress_level(z: float) -> float:
    try:
        return 3 / (1 + math.exp(-STRESS_K * (z - STRESS_Z0)))
    except OverflowError:  # JS gives Infinity, so 3 / Infinity = 0
        return 0.0


@dataclass
class StressResult:
    minutes: list
    hourly: list
    low_min: int
    medium_min: int
    high_min: int
    average: Optional[float]
    provisional: bool
    reference_hr: Optional[float]
    sigma_bpm: float
    day_aggregate: Optional[float]


def stress(start: float, end: float, hr: Sequence[tuple[float, float]], steps, excluded: Sequence[tuple[float, float]],
           baseline: BaselineState) -> StressResult:
    """`steps` is per minute of the grid (a sequence or mapping; missing counts as 0); `excluded` is [start, end)."""
    means = minute_mean_hr(hr, start, end)
    n = len(means)
    provisional = not is_usable(baseline)
    sigma_bpm = FALLBACK_SIGMA_BPM if provisional else sigma(baseline)
    blocked = bytearray(n)
    for s, e in excluded:
        for m in range(max(0, math.floor((s - start) / 60)), min(n, math.ceil((e - start) / 60))):
            blocked[m] = 1
    step_at = steps.get if hasattr(steps, 'get') else (lambda m: steps[m] if m < len(steps) else None)
    for m in range(n):
        if not step_at(m):
            continue
        for j in range(max(0, m - STILL_WINDOW_MIN), min(n - 1, m + STILL_WINDOW_MIN) + 1):
            blocked[j] = 1
    still = [None if bpm is None or blocked[m] else bpm for m, bpm in enumerate(means)]
    # As in pulse: hour = minutes since local midnight / 60, so a DST day's later hours are off by one.
    hour_means = []
    h = 0
    while h * 60 < n:
        xs = [v for v in still[h * 60:h * 60 + 60] if v is not None]
        if is_waking_hour_of_day(h) and len(xs) >= MIN_HOUR_STILL_MINUTES:
            hour_means.append(_mean(xs))
        h += 1
    day_aggregate = quantile(sorted(hour_means), DAYTIME_HR_AGGREGATE_PERCENTILE) if hour_means else None
    # A baseline with no accepted day holds a placeholder centre; use today's own aggregate instead.
    reference_hr = baseline.baseline if baseline.n_valid > 0 else day_aggregate
    minutes = [None if bpm is None or reference_hr is None else stress_level((bpm - reference_hr) / sigma_bpm)
               for bpm in still]
    hourly = []
    h = 0
    while h * 60 < n:
        hourly.append(_mean(minutes[h * 60:h * 60 + 60]))
        h += 1
    scored = [v for v in minutes if v is not None]
    return StressResult(
        minutes=minutes, hourly=hourly,
        low_min=sum(1 for v in scored if v < MEDIUM_FROM),
        medium_min=sum(1 for v in scored if MEDIUM_FROM <= v < HIGH_FROM),
        high_min=sum(1 for v in scored if v >= HIGH_FROM),
        average=_mean(scored), provisional=provisional, reference_hr=reference_hr, sigma_bpm=sigma_bpm,
        day_aggregate=day_aggregate)


def longest_run(xs: Sequence[Optional[float]], start: float) -> Optional[dict]:
    """pulse src/server/pipeline/scores.ts longestRun with `v >= 2`: the longest run of high minutes."""
    best = None
    run_start = -1
    for m in range(len(xs) + 1):
        if m < len(xs) and xs[m] is not None and xs[m] >= HIGH_FROM:
            if run_start < 0:
                run_start = m
        elif run_start >= 0:
            if best is None or m - run_start > best['minutes']:
                best = {'start': start + run_start * 60, 'minutes': m - run_start}
            run_start = -1
    return best


@dataclass
class StressDay:
    """One local day's two-pass Stress Monitor (pulse stage1.ts + scores.ts scoreStress)."""
    hr_count: int
    hr_minutes_am: int
    hr_minutes_pm: int
    day_aggregate: Optional[float]
    minute_hr: list        # mean HR per minute of the day, or None
    still: list            # minute HR kept by the still mask (stage 1), or None


def stage1(start: float, end: float, hr: Sequence[tuple[float, float]], steps, excluded) -> StressDay:
    """pulse src/server/pipeline/stage1.ts stage1Day: the still mask, the day's aggregate and its HR minutes."""
    day_hr = [(ts, bpm) for ts, bpm in hr if start <= ts < end]
    means = minute_mean_hr(day_hr, start, end)
    n = len(means)
    probe = stress(start, end, day_hr, steps, excluded, MASK_BASELINE)
    still = [None if v is None else means[m] for m, v in enumerate(probe.minutes)]
    noon = min(n, 720)
    return StressDay(len(day_hr), sum(v is not None for v in means[:noon]), sum(v is not None for v in means[noon:]),
                     probe.day_aggregate, means, still)


def stage2(start: float, end: float, still: Sequence[Optional[float]], prior_aggregates: Sequence[Optional[float]]):
    """pulse scores.ts scoreStress: re-score the stored still minutes against the fold of earlier days.
    Returns (StressResult, row) with row = pulse's StressRow (latest / longestHigh in unix seconds)."""
    baseline = fold_daytime_baseline(prior_aggregates)
    st = stress(start, end, [(start + m * 60, bpm) for m, bpm in enumerate(still) if bpm is not None], {}, [], baseline)
    last = next((m for m in range(len(st.minutes) - 1, -1, -1) if st.minutes[m] is not None), -1)
    row = {'provisional': st.provisional, 'average': st.average, 'low_min': st.low_min, 'medium_min': st.medium_min,
           'high_min': st.high_min, 'latest': None if last < 0 else {'ts': start + last * 60, 'value': st.minutes[last]},
           'longest_high': longest_run(st.minutes, start), 'reference_hr': st.reference_hr,
           'sigma_bpm': st.sigma_bpm, 'baseline_days': baseline.n_valid, 'baseline_status': baseline.status,
           'hourly': st.hourly}
    return st, row


# ── Sleep need and debt ───────────────────────────────────────────────────────
# Ported from pulse src/core/scoring/sleep.ts (personalizedNeedHours, creditedSleepMin, round1, ledger).

DEFAULT_SLEEP_NEED_HOURS = 8.0
MIN_NEED_NIGHTS = 7
MAX_NEED_HOURS = 9.5
NEED_WINDOW_NIGHTS = 28  # pulse scores.ts: f.nights.slice(-28)
DEFAULT_WINDOW_NIGHTS = 14
ON_TARGET_BAND_MIN = 10.0
DEBT_CARRY = 0.55


def population_need_floor_hours(age: Optional[float]) -> float:
    if age is None or age <= 0:
        return 8.0
    return 9.0 if age < 18 else 8.0


def personalized_need_hours(nightly_hours: Sequence[float], age: Optional[float]) -> float:
    floor = population_need_floor_hours(age)
    xs = sorted(h for h in nightly_hours if h > 0.0)
    if len(xs) < MIN_NEED_NIGHTS:
        return min(max(DEFAULT_SLEEP_NEED_HOURS, floor), MAX_NEED_HOURS)
    pos = 0.75 * (len(xs) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(xs) - 1)
    q = xs[lo] + (pos - lo) * (xs[hi] - xs[lo])
    return min(max(q, floor), MAX_NEED_HOURS)


def credited_sleep_min(main_sleep_min: Optional[float], nap_sleep_min: float = 0.0) -> Optional[float]:
    if main_sleep_min is None or not main_sleep_min > 0.0:
        return None
    return main_sleep_min + max(nap_sleep_min, 0.0)


def round1(v: float) -> float:
    """Half away from zero to 1 dp."""
    scaled = v * 10.0
    return (math.ceil(scaled - 0.5) if scaled < 0.0 else math.floor(scaled + 0.5)) / 10.0


def _next_debt(need_min: float, current: float, slept_min: float) -> float:
    calculated = DEBT_CARRY * max(need_min + current - slept_min, 0.0)
    return 0.0 if calculated < ON_TARGET_BAND_MIN else calculated


def ledger(series: Sequence[tuple[str, Optional[float]]], need_hours: float = DEFAULT_SLEEP_NEED_HOURS,
           window: int = DEFAULT_WINDOW_NIGHTS) -> dict:
    """Debt over the most recent `window` nights with usable sleep, from chronological (day, sleptMin) rows."""
    need_min = max(need_hours, 0.0) * 60.0
    cap = max(window, 1)
    windowed = [(d, s) for d, s in series if (s or 0.0) > 0.0][-cap:]
    nights, debt = [], 0.0
    for day, slept in windowed:
        slept_min = slept or 0.0
        debt = _next_debt(need_min, debt, slept_min)
        nights.append({'day': day, 'slept_min': slept_min, 'delta_min': slept_min - need_min})
    balance = -round1(debt)
    balance = 0.0 if balance == 0 else balance  # -0.0 from round1(0)
    return {'balance_min': balance, 'nights': nights, 'need_min': need_min, 'night_count': len(nights),
            'is_debt': balance < 0.0, 'magnitude_min': abs(balance)}


@dataclass(frozen=True)
class SleepNight:
    """One wake day's sleep as pulse scores it: the main sleep's asleep minutes (None without a main sleep) and
    the asleep minutes of the day's other sessions (naps)."""
    day: date
    main_asleep_min: Optional[float]
    nap_asleep_min: float = 0.0


@dataclass(frozen=True)
class SleepDebt:
    need_hours: float         # for the night ending on the day: 28 main nights before it
    need_nights: int
    tonight_need_hours: float  # including the day's own night (pulse scorePlanner's tonightNeed)
    credited_min: Optional[float]
    debt_min: float           # ledger magnitude, 14 credited nights up to and including the day


def sleep_debt(nights: Sequence[SleepNight], day: date, age: Optional[float]) -> SleepDebt:
    """pulse scores.ts scoreSleep's need and ledger for `day`. `nights` holds every wake day up to `day` that
    has a session, in any order (days without one need no entry)."""
    by_day = {n.day: n for n in nights if n.day <= day}
    mains = sorted(d for d, n in by_day.items() if n.main_asleep_min is not None)
    prior = [by_day[d].main_asleep_min / 60 for d in mains if d < day][-NEED_WINDOW_NIGHTS:]
    need = personalized_need_hours(prior, age)
    with_today = [by_day[d].main_asleep_min / 60 for d in mains][-NEED_WINDOW_NIGHTS:]
    series = []
    for d in mains:
        naps = by_day.get(d - timedelta(days=1))
        series.append((d.isoformat(), credited_sleep_min(by_day[d].main_asleep_min, naps.nap_asleep_min if naps else 0.0)))
    today = by_day.get(day)
    credited = series[-1][1] if today and today.main_asleep_min is not None else None
    return SleepDebt(need, min(len(prior), NEED_WINDOW_NIGHTS), personalized_need_hours(with_today, age), credited,
                     ledger(series, need)['magnitude_min'])


# ── Sleep Regularity Index ────────────────────────────────────────────────────
# Ported from pulse src/core/algorithms/sleepRegularity.ts and scores.ts sleepRegularity (Phillips et al. 2017).

SRI_WINDOW_DAYS = 7
MIN_PER_DAY = 1440
COVERED_MINUTES = 720


def sleep_regularity_index(sessions: Sequence[tuple[float, float]], window_start: float,
                           covered: Optional[Sequence[bool]] = None) -> Optional[float]:
    covered = [True] * SRI_WINDOW_DAYS if covered is None else list(covered)
    n = len(covered) * MIN_PER_DAY
    asleep = bytearray(n)

    def minute(ts):
        return min(n, max(0, math.ceil((ts - window_start) / 60)))
    for s, e in sessions:
        a, b = minute(s), minute(e)
        if b > a:
            asleep[a:b] = b'\x01' * (b - a)
    # As in pulse: t + 24 h is absolute time, so a DST night compares clock times 1 h apart.
    same = pairs = 0
    for d in range(len(covered) - 1):
        if not covered[d] or not covered[d + 1]:
            continue
        lo = d * MIN_PER_DAY
        first, second = asleep[lo:lo + MIN_PER_DAY], asleep[lo + MIN_PER_DAY:lo + 2 * MIN_PER_DAY]
        pairs += MIN_PER_DAY
        same += sum(1 for x, y in zip(first, second) if x == y)
    return None if pairs == 0 else -100 + (200 * same) / pairs


def sri_display(sri: float) -> float:
    return max(0, sri)


def sri_consistency(sri: Optional[float]) -> Optional[float]:
    return None if sri is None else sri_display(sri) / 100


def sri_covered(hr_minutes: dict, day: date) -> list[bool]:
    """Period k (noon of day-7+k to noon of the next day) is covered with >= 720 minutes of HR:
    hrMinutesPm(day-7+k) + hrMinutesAm(day-6+k). `hr_minutes` maps a day to (am, pm)."""
    out = []
    for k in range(SRI_WINDOW_DAYS):
        pm = hr_minutes.get(day - timedelta(days=7 - k), (0, 0))[1]
        am = hr_minutes.get(day - timedelta(days=6 - k), (0, 0))[0]
        out.append(pm + am >= COVERED_MINUTES)
    return out


# ── Streaks ───────────────────────────────────────────────────────────────────

STREAK_TODAY_MIN = 6 * 60  # pulse src/server/queries/settings.ts
STEP_TARGET = 7000          # pulse src/server/queries/metric.ts
STEP_SPAN = 365             # RANGE_DAYS["1y"]


def wear_streak(days: Sequence[tuple[date, int, int]], today: date) -> Optional[dict]:
    """pulse settings.ts getWearStreak. `days` are (day, hr sample count, HR minutes) for days on or before
    today, newest first. A missing day ends the streak; today neither counts nor breaks it below 6 h of HR."""
    expected, as_of, count = today, None, 0
    for day, hr_count, minutes in days:
        if day != expected:
            break
        expected = day - timedelta(days=1)
        if day == today and minutes < STREAK_TODAY_MIN:
            continue
        if hr_count <= 0:
            break
        as_of = as_of or day
        count += 1
    return {'days': count, 'as_of': as_of.isoformat()} if count > 0 and as_of else None


def steps_goal(steps: dict, day: date, is_today: bool) -> dict:
    """pulse metric.ts goal section: the run of days with >= 7,000 steps ending on `day` (today counts once met,
    until then the run ends yesterday), the longest run over the 365 days ending on `day`, and days met of the last 30."""
    def met(d):
        return (steps.get(d) or 0) >= STEP_TARGET
    d = day - timedelta(days=1) if is_today and not met(day) else day
    streak = 0
    while met(d) and streak < 2 * STEP_SPAN:
        streak += 1
        d -= timedelta(days=1)
    longest = run = 0
    for k in range(STEP_SPAN - 1, -1, -1):
        run = run + 1 if met(day - timedelta(days=k)) else 0
        longest = max(longest, run)
    return {'target': STEP_TARGET, 'streak': streak, 'longest': longest,
            'met': sum(met(day - timedelta(days=k)) for k in range(30)), 'days': 30}
