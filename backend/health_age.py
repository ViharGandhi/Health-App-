"""Health Age: Google's Coachable Health Age (CHA), pure functions. Decisions: backend/HEALTH_AGE.md.

Lee et al., "Personalized health coaching via coachable health age and counterfactual wearable trajectories",
arXiv:2611.08568v1, §4.1.1-4.1.5 and Supp. Table 1; verified constants in docs/plans/health-age-cha-spec.md.

    Delta = (1/G) * sum(w_i * ln HR_i),  G = 0.1        (no cap, no shrinkage, no renormalisation)
    HealthAge = max(18, Age + Delta)

A snapshot is computed for a Sunday from the 90 days ending the Saturday before (the 90-day window ending on the
evaluation day, which is that Saturday). The window splits into 7-day weeks counted back from that Saturday (12 whole
weeks and a 6-day remainder); a week is valid with at least 2 complete days (steps, main sleep and resting HR all
present); at least 5 valid weeks are needed, else the snapshot is "building". The inputs are means over the complete
days of the valid weeks. A missing core domain gives no result ("building"), never a silently dropped term.

The pace of aging is not part of Google's method: `pace` is our own documented estimate (see HEALTH_AGE.md).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import math
from math import log
import random
from statistics import mean, stdev
from typing import Optional

VERSION = 'cha-v1'
G = 0.1
MIN_HEALTH_AGE = 18.0
W_RHR, W_STEPS, W_SLEEP, W_AZM = 0.7066, 0.4773, 0.8790, 0.6950
W_OPTIONAL = 1.0
WINDOW_DAYS = 90
MIN_VALID_WEEKS = 5
MIN_DAYS_PER_WEEK = 2
MIN_REGULARITY_NIGHTS = 14
REGULARITY_CAP_MIN = 120.0
HISTORY_WEEKS = 26
# Pace: a slope over less than one window length mostly measures how the overlapping 90-day windows slide.
PACE_MIN_SNAPSHOTS = 13
PACE_RANGE = (-1.0, 3.0)
DAYS_PER_YEAR = 365.2425

LABELS = {'rhr': 'Resting heart rate', 'steps': 'Daily steps', 'sleep': 'Sleep duration',
          'azm': 'Active Zone Minutes', 'sleep_regularity': 'Sleep regularity', 'vo2': 'VO2 max'}
UNITS = {'rhr': 'bpm', 'steps': 'steps/day', 'sleep': 'h/night', 'azm': 'min/week', 'sleep_regularity': 'min SD',
         'vo2': 'mL/kg/min'}
CORE = ('rhr', 'steps', 'sleep', 'azm')
WEIGHTS = {'rhr': W_RHR, 'steps': W_STEPS, 'sleep': W_SLEEP, 'azm': W_AZM,
           'sleep_regularity': W_OPTIONAL, 'vo2': W_OPTIONAL}


# --- Hazard ratios (ln HR) per domain, Supp. Table 1 -------------------------------------------------

def ln_hr_rhr(bpm: float) -> float:
    """0 up to 60; ln 1.08 per 10 bpm to 70; then linear to ln 1.33 at 90, continued linearly above 90 (Eq. 3)."""
    if bpm <= 60:
        return 0.0
    if bpm <= 70:
        return (bpm - 60) / 10 * log(1.08)
    return log(1.08) + (bpm - 70) / 20 * (log(1.33) - log(1.08))


def ln_hr_steps(steps: float) -> float:
    """(min(steps, 9000) - 8000) / 1000 * ln 0.88; no floor."""
    return (min(steps, 9000) - 8000) / 1000 * log(0.88)


def ln_hr_sleep(hours: float) -> float:
    if hours < 6:
        return (6 - hours) * log(1.20)
    if hours <= 9:
        return 0.0
    return (hours - 9) * log(1.34)


def ln_hr_azm(minutes_per_week: float) -> float:
    a = minutes_per_week
    if a < 115:
        return 0.0
    if a <= 245:
        return (a - 115) / 130 * log(0.76)
    if a <= 418:
        return log(0.76) + (a - 245) / 173 * (log(0.71) - log(0.76))
    if a <= 500:
        return log(0.71) + (a - 418) / 82 * (log(0.68) - log(0.71))
    return log(0.68)


def expected_vo2(age: float, female: bool, weight_lb: float) -> float:
    """FRIEND registry expected VO2 max (mL/kg/min)."""
    return 79.9 - 0.39 * age - 13.7 * female - 0.127 * weight_lb


def ln_hr_vo2(vo2: float, age: float, female: bool, weight_lb: float) -> float:
    return (vo2 - expected_vo2(age, female, weight_lb)) / 3.5 * log(0.88)


def ln_hr_sleep_regularity(sd_min: float) -> float:
    """SD of the main-sleep midpoint in minutes, capped at 120."""
    sd = min(sd_min, REGULARITY_CAP_MIN)
    if sd <= 30:
        return 0.0
    if sd <= 60:
        return (sd - 30) / 30 * log(1.16)
    if sd <= 90:
        return log(1.16) + (sd - 60) / 30 * (log(1.52) - log(1.16))
    return log(1.52) + (sd - 90) / 30 * (log(2.11) - log(1.52))


def years(weight: float, ln_hr: float) -> float:
    """A domain's contribution to Delta, in years."""
    return weight * ln_hr / G


def core_delta(rhr: float, steps: float, sleep_hours: float, azm_week: float) -> float:
    return (years(W_RHR, ln_hr_rhr(rhr)) + years(W_STEPS, ln_hr_steps(steps))
            + years(W_SLEEP, ln_hr_sleep(sleep_hours)) + years(W_AZM, ln_hr_azm(azm_week)))


def health_age(age: float, delta: float) -> float:
    return max(MIN_HEALTH_AGE, age + delta)


def age_years(birth: date, day: date) -> float:
    """Decimal chronological age on `day`."""
    return (day - birth).days / DAYS_PER_YEAR


# --- Daily inputs and the weekly snapshot ------------------------------------------------------------

@dataclass(frozen=True)
class DayInput:
    day: date
    steps: Optional[float] = None         # daily step total
    sleep_min: Optional[float] = None     # main sleep, minutes asleep
    rhr: Optional[float] = None           # Fitbit's daily resting HR (bpm)
    azm: Optional[float] = None           # Fitbit Active Zone Minutes for the day
    zone_min: Optional[float] = None      # fallback lower bound: 2 x vigorous+peak heart-rate-zone minutes
    midpoint_min: Optional[float] = None  # main-sleep midpoint, minutes after the previous local noon

    @property
    def complete(self) -> bool:
        return bool(self.steps and self.steps > 0 and self.sleep_min and self.sleep_min > 0
                    and self.rhr and self.rhr > 0)


def last_sunday(day: date) -> date:
    """The latest Sunday on or before `day`."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def window(sunday: date) -> tuple[date, date]:
    """The 90 days ending the Saturday before `sunday`."""
    end = sunday - timedelta(days=1)
    return end - timedelta(days=WINDOW_DAYS - 1), end


def weeks(sunday: date) -> list[tuple[date, date]]:
    """The window's weeks, newest first: 7-day blocks ending on Saturdays; the oldest block has 6 days."""
    start, end = window(sunday)
    out = []
    right = end
    while right >= start:
        out.append((max(start, right - timedelta(days=6)), right))
        right -= timedelta(days=7)
    return out


def _domain(key: str, value: Optional[float], ln_hr: Optional[float], included: bool, note: Optional[str] = None,
            source: Optional[str] = None) -> dict:
    weight = WEIGHTS[key]
    return {'key': key, 'label': LABELS[key], 'unit': UNITS[key], 'core': key in CORE, 'included': included,
            'value': value, 'weight': weight, 'ln_hr': ln_hr,
            'years': years(weight, ln_hr) if included and ln_hr is not None else None,
            'note': note, 'source': source}


def evaluate(days: dict[date, DayInput], sunday: date, *, vo2: Optional[tuple[float, bool, float]] = None,
             age: Optional[float] = None) -> dict:
    """The snapshot for `sunday`. `vo2` = (VO2 max, female, weight lb), only when the profile has sex and weight
    (it needs `age` too). The result is JSON-ready and never includes the chronological age: Health Age is applied
    on read (`present`)."""
    start, end = window(sunday)
    valid_weeks, complete = 0, []
    for left, right in weeks(sunday):
        week = [days[d] for d in (left + timedelta(days=i) for i in range((right - left).days + 1))
                if d in days and days[d].complete]
        if len(week) >= MIN_DAYS_PER_WEEK:
            valid_weeks += 1
            complete += week
    nights = [days[d].midpoint_min for d in (start + timedelta(days=i) for i in range(WINDOW_DAYS))
              if d in days and days[d].midpoint_min is not None]

    rhr = mean(d.rhr for d in complete) if complete else None
    steps = mean(d.steps for d in complete) if complete else None
    sleep_h = mean(d.sleep_min for d in complete) / 60 if complete else None
    azm_days = [d.azm for d in complete if d.azm is not None]
    zone_days = [d.zone_min for d in complete if d.zone_min is not None]
    if azm_days:
        azm, azm_source = 7 * mean(azm_days), 'active_zone_minutes'
    elif zone_days:
        azm, azm_source = 7 * mean(zone_days), 'heart_rate_zones'
    else:
        azm, azm_source = None, None

    domains = [
        _domain('rhr', rhr, None if rhr is None else ln_hr_rhr(rhr), rhr is not None,
                None if rhr is not None else 'No resting heart rate in the window', 'fitbit_daily_resting_hr'),
        _domain('steps', steps, None if steps is None else ln_hr_steps(steps), steps is not None,
                None if steps is not None else 'No step totals in the window'),
        _domain('sleep', sleep_h, None if sleep_h is None else ln_hr_sleep(sleep_h), sleep_h is not None,
                None if sleep_h is not None else 'No main sleep in the window'),
        _domain('azm', azm, None if azm is None else ln_hr_azm(azm), azm is not None,
                'Lower bound from vigorous and peak heart-rate-zone minutes' if azm_source == 'heart_rate_zones'
                else None if azm is not None else 'No Active Zone Minutes in the window', azm_source),
    ]
    if len(nights) >= MIN_REGULARITY_NIGHTS:
        sd = min(stdev(nights), REGULARITY_CAP_MIN)
        domains.append(_domain('sleep_regularity', sd, ln_hr_sleep_regularity(sd), True,
                               f'SD of {len(nights)} main-sleep midpoints'))
    else:
        domains.append(_domain('sleep_regularity', None, None, False,
                               f'Not included: needs {MIN_REGULARITY_NIGHTS} nights ({len(nights)} so far)'))
    if vo2 is not None and age is not None:
        value, female, weight_lb = vo2
        domains.append(_domain('vo2', value, ln_hr_vo2(value, age, female, weight_lb), True, source='fitbit_estimate'))
    else:
        domains.append(_domain('vo2', None, None, False,
                               'Not included: needs your sex and weight, which your profile does not hold yet'))

    missing = [d['key'] for d in domains if d['core'] and not d['included']]
    ready = valid_weeks >= MIN_VALID_WEEKS and not missing
    return {'version': VERSION, 'sunday': sunday.isoformat(), 'window': {'start': start.isoformat(),
                                                                        'end': end.isoformat()},
            'state': 'ready' if ready else 'building', 'valid_weeks': valid_weeks, 'required_weeks': MIN_VALID_WEEKS,
            'complete_days': len(complete), 'missing': missing if valid_weeks >= MIN_VALID_WEEKS else [],
            'delta_years': sum(d['years'] for d in domains if d['included']) if ready else None,
            'domains': domains}


def evaluate_range(days: dict[date, DayInput], sundays: list[date], **kw) -> dict[date, dict]:
    return {sunday: evaluate(days, sunday, **kw) for sunday in sundays}


def history_sundays(latest: date) -> list[date]:
    """The 26 Sundays ending with `latest`, oldest first."""
    return [latest - timedelta(days=7 * k) for k in range(HISTORY_WEEKS - 1, -1, -1)]


def pace(points: list[tuple[date, float]]) -> dict:
    """Our own estimate, not Google's: years of Health Age gained per calendar year over the snapshot history,
    1 + the least-squares slope of Delta against time (a flat Delta ages at 1.0x). Needs PACE_MIN_SNAPSHOTS ready
    snapshots; clamped to PACE_RANGE for the scale."""
    if len(points) < PACE_MIN_SNAPSHOTS:
        return {'state': 'building', 'value': None, 'snapshots': len(points), 'required': PACE_MIN_SNAPSHOTS}
    first = points[0][0]
    xs = [(d - first).days / DAYS_PER_YEAR for d, _ in points]
    ys = [v for _, v in points]
    mx, my = mean(xs), mean(ys)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
    raw = 1 + slope
    return {'state': 'ready', 'value': round(min(PACE_RANGE[1], max(PACE_RANGE[0], raw)), 2), 'raw': raw,
            'snapshots': len(points), 'required': PACE_MIN_SNAPSHOTS}


def ready_estimate(snapshot: dict) -> Optional[str]:
    """The Sunday the score should first be ready if every coming week is valid (None when it is ready, or when a
    core domain is missing with enough weeks)."""
    if snapshot['state'] == 'ready' or snapshot['missing']:
        return None
    weeks_short = max(1, MIN_VALID_WEEKS - snapshot['valid_weeks'])
    return (date.fromisoformat(snapshot['sunday']) + timedelta(days=7 * weeks_short)).isoformat()


def present(snapshots: dict[date, dict], latest: date, today: date, birth: Optional[date], *, is_mock: bool,
            finalized: Optional[set] = None, shown: Optional[date] = None) -> dict:
    """The /api/health-age response from the stored or computed snapshots (Health Age applied with the age on each
    Sunday). `shown`: one of the loaded Sundays to present instead of the latest (the screen's week switcher); its
    history and pace use the Sundays up to it. Anything else falls back to the latest."""
    if shown not in snapshots or shown > latest:
        shown = latest
    current = snapshots[shown]

    def aged(sunday: date, snap: dict):
        if snap['delta_years'] is None or birth is None:
            return None
        return health_age(age_years(birth, sunday), snap['delta_years'])

    history = [{'date': s.isoformat(), 'state': snap['state'], 'valid_weeks': snap['valid_weeks'],
                'delta_years': snap['delta_years'], 'health_age': aged(s, snap),
                'chronological_age': age_years(birth, s) if birth else None}
               for s, snap in sorted(snapshots.items()) if s <= shown]
    chronological = age_years(birth, shown) if birth else None
    value = aged(shown, current)
    next_update = latest + timedelta(days=7)
    return {
        'is_mock': is_mock, 'version': VERSION, 'state': current['state'], 'as_of': shown.isoformat(),
        'latest': latest.isoformat(),
        'window': current['window'], 'needs_birth_date': birth is None,
        'chronological_age': chronological, 'health_age': value, 'delta_years': current['delta_years'],
        'valid_weeks': current['valid_weeks'], 'required_weeks': current['required_weeks'],
        'missing': current['missing'], 'ready_estimate': ready_estimate(current),
        'contributors': current['domains'],
        'pace': {**pace([(date.fromisoformat(h['date']), h['delta_years']) for h in history
                         if h['delta_years'] is not None]), 'label': 'Ojas estimate'},
        'history': history,
        'next_update': next_update.isoformat(), 'next_update_in_days': (next_update - today).days,
        'finalized': shown in finalized if finalized is not None else False,
        'notes': ('Estimate, not a medical assessment. Health Age follows Google\'s Coachable Health Age method '
                  '(research preprint) with Fitbit inputs; the pace of aging is an Ojas estimate, not part of '
                  'that method.'),
    }


# --- Demo ------------------------------------------------------------------------------------------

DEMO_AGE = 35


def demo_days(start: date, end: date) -> dict[date, DayInput]:
    """A synthetic, calendar-seeded athlete (no stored data): a slow fitness gain over the months, weekly
    rhythm, late weekend nights and a few nights without the band."""
    out = {}
    d = start
    while d <= end:
        rng = random.Random(d.toordinal() * 104729 + 17)
        trend = 0.5 + 0.5 * math.sin(2 * math.pi * d.toordinal() / 730)
        weekend = d.weekday() >= 5
        if d.toordinal() % 29 != 0:  # a night and day without the band
            late = weekend and rng.random() < .45
            out[d] = DayInput(
                day=d,
                steps=max(800, round(9300 + 900 * trend + (1800 if weekend else 0) + rng.gauss(0, 1800))),
                sleep_min=max(240, 452 + (35 if weekend else 0) - (50 if late else 0) + rng.gauss(0, 32)),
                rhr=round(58.5 - 2.2 * trend + rng.gauss(0, 1.3), 1),
                azm=max(0, round((48 if d.weekday() in (0, 1, 3, 5, 6) else 6) + 10 * trend + rng.gauss(0, 12))),
                midpoint_min=900 + (55 if late else 0) + rng.gauss(0, 26),
            )
        d += timedelta(days=1)
    return out


def demo_response(today: date, age: Optional[float], week: Optional[date] = None) -> dict:
    latest = last_sunday(today)
    sundays = history_sundays(latest)
    days = demo_days(window(sundays[0])[0], latest - timedelta(days=1))
    snapshots = evaluate_range(days, sundays)
    years_old = DEMO_AGE if age is None else age
    birth = latest - timedelta(days=round(years_old * DAYS_PER_YEAR) + 120)
    return present(snapshots, latest, today, birth, is_mock=True, shown=week)

