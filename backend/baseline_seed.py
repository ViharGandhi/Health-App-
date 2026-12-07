"""One-time baseline seed: the personal ranges the official Fitbit app shows, as Recovery's early reference prior.

Entered once (HRV, resting HR, breathing rate), then locked: stored in `baselines` (source 'manual', at most one row
per user and metric, 0005) and never edited. After that only the user's own nights move the baseline.

Conversion (the inverse of recovery_analytics.typical_ranges, which shows "your typical range" as the scoring
reference's median +/- one robust SD, HRV in log space):
    HRV:              center = (ln low + ln high) / 2,  spread = (ln high - ln low) / 2   (ln ms)
    RHR, breathing:   center = (low + high) / 2,        spread = (high - low) / 2
Resting HR also changes method: the Fitbit app's range is Fitbit's daily resting HR, while Recovery compares our
sleep resting HR (sleep_rhr, ASLEEP_TIME_WEIGHTED_V1), which ran a median 5.3 bpm lower on the real account. The
center is moved by the median of (our sleep RHR - Fitbit's daily RHR) over the user's own days with both; until
MIN_RHR_PAIRS such days exist the resting-HR seed is not used.

Blending (Recovery's formula is unchanged; only its reference lists gain pseudo-nights): for the day being scored,
each window day of Recovery's baseline (D-67..D-8) that falls before the user's first own reading of that metric gets
one pseudo-night. The pseudo-nights are the seed's normal quantiles, scaled so that on their own they give exactly
the seed's center and spread under Recovery's median / 1.4826 x MAD. As the window slides past the first own
reading, real nights replace them one per day; once the window starts on or after that first reading the seed has
no effect. Gaps in the user's own data later on are never filled.

Skin temperature is not seeded: the Fitbit app shows it as a variation from a personal baseline, while Recovery's
reference is the absolute nightly temperature (degrees C), so there is no center to map it onto.
"""
from __future__ import annotations

from datetime import date, timedelta
from math import exp, log
from statistics import NormalDist, median
from typing import Optional

from recovery_score import baseline_bounds

# metric -> (unit, plausible low, plausible high). The Fitbit app's ranges must fall inside.
METRICS = {
    'hrv': ('ms', 5.0, 250.0),
    'rhr': ('bpm', 30.0, 120.0),
    'respiratory_rate': ('/min', 5.0, 40.0),
}
MAD_SD = 1.4826
MIN_RHR_PAIRS = 7


class SeedLocked(Exception):
    """A seed is already saved for this user."""


def validate(ranges: dict) -> dict[str, tuple[float, float]]:
    """{metric: (low, high)} for the metrics given; ValueError for an unknown metric or an implausible range."""
    out = {}
    for metric, pair in ranges.items():
        if pair is None:
            continue
        if metric not in METRICS:
            raise ValueError(f'Unknown metric {metric}')
        unit, low_limit, high_limit = METRICS[metric]
        low, high = float(pair[0]), float(pair[1])
        if not (low_limit <= low < high <= high_limit):
            raise ValueError(f'{metric} range must satisfy {low_limit:g} <= low < high <= {high_limit:g} {unit}')
        out[metric] = (low, high)
    if not out:
        raise ValueError('Enter at least one range')
    return out


def reference(metric: str, low: float, high: float) -> tuple[float, float]:
    """(center, spread) in Recovery's units: ln ms for HRV, else the metric's own unit."""
    if metric == 'hrv':
        return (log(low) + log(high)) / 2, (log(high) - log(low)) / 2
    return (low + high) / 2, (high - low) / 2


def pseudo_values(center: float, spread: float, n: int) -> list[float]:
    """n values whose median is `center` and whose 1.4826 x MAD is `spread` (normal quantiles, rescaled)."""
    if n <= 0:
        return []
    q = [NormalDist().inv_cdf((i + 0.5) / n) for i in range(n)]
    m = median(abs(x) for x in q)
    if m == 0:
        return [center] * n
    return [center + spread / MAD_SD * x / m for x in q]


class BaselineSeed:
    """A saved seed and the date of the user's first own reading per metric (None: none yet)."""

    def __init__(self, ranges: dict[str, tuple[float, float]], first_days: dict[str, Optional[date]],
                 entered_at=None, rhr_offset: Optional[float] = None):
        self.ranges = ranges
        self.first_days = first_days
        self.entered_at = entered_at
        self.rhr_offset = rhr_offset  # our sleep RHR - Fitbit's daily RHR (median); None: not enough days yet

    def applies(self, metric: str) -> bool:
        return metric in self.ranges and (metric != 'rhr' or self.rhr_offset is not None)

    def reference(self, metric: str) -> tuple[float, float]:
        """The seed's (center, spread) in Recovery's units and method."""
        center, spread = reference(metric, *self.ranges[metric])
        return (center + self.rhr_offset, spread) if metric == 'rhr' else (center, spread)

    def pseudo_days(self, metric: str, day: date) -> list[date]:
        """The window days of Recovery's baseline for `day` that precede the first own reading of `metric`."""
        start, end = baseline_bounds(day)
        first = self.first_days.get(metric)
        stop = end if first is None else min(end, first - timedelta(days=1))
        return [start + timedelta(days=i) for i in range((stop - start).days + 1)]

    def augment(self, history: dict[str, list[dict]], day: date) -> dict[str, list[dict]]:
        """`history` with the seed's pseudo-nights added for scoring `day` (a new dict; the input is unchanged)."""
        out = dict(history)
        for metric in self.ranges:
            days = self.pseudo_days(metric, day)
            if not days or not self.applies(metric):
                continue
            method = None
            if metric == 'rhr':
                # Same method as today's reading, so the pseudo-nights pass Recovery's same-method filter; with no
                # comparable reading today Recovery uses no RHR reference, and none is added.
                method = next((p.get('method') for p in history.get('rhr', []) if p['date'] == day.isoformat()), None)
                if method is None:
                    continue
            values = pseudo_values(*self.reference(metric), len(days))
            if metric == 'hrv':
                values = [exp(v) for v in values]
            points = [{'date': d.isoformat(), 'value': v, 'method': method, 'seed': True} for d, v in zip(days, values)]
            out[metric] = sorted(points + list(history.get(metric, [])), key=lambda p: p['date'])
        return out


# --- Storage -----------------------------------------------------------------------------------------

def read_ranges(conn, user_id: int) -> tuple[dict[str, tuple[float, float]], Optional[object]]:
    rows = conn.execute("SELECT metric, low, high, entered_at FROM baselines WHERE user_id = %s AND source = 'manual'",
                        (user_id,)).fetchall()
    return {metric: (low, high) for metric, low, high, _ in rows if metric in METRICS}, \
        min((entered for *_, entered in rows), default=None)


def first_days(conn, user_id: int) -> dict[str, Optional[date]]:
    """The first day with an own reading of each seeded metric, as Recovery reads them (daily HRV and breathing rate,
    our sleep resting HR)."""
    from sleep_rhr import METHOD
    hrv, resp = conn.execute(
        'SELECT min(day) FILTER (WHERE hrv_ms > 0), min(day) FILTER (WHERE resp_bpm > 0) FROM daily_metrics '
        'WHERE user_id = %s', (user_id,)).fetchone()
    rhr = conn.execute('SELECT min(day) FROM sleep_rhr WHERE user_id = %s AND method = %s',
                       (user_id, METHOD)).fetchone()[0]
    return {'hrv': hrv, 'rhr': rhr, 'respiratory_rate': resp}


def rhr_offset(conn, user_id: int) -> tuple[Optional[float], int]:
    """(median of our sleep RHR - Fitbit's daily RHR over the user's days with both, or None under MIN_RHR_PAIRS
    days; the number of such days)."""
    from sleep_rhr import METHOD
    median_gap, pairs = conn.execute(
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY (s.payload->>'value')::float8 - d.google_rhr_bpm), "
        'count(*) FROM sleep_rhr s JOIN daily_metrics d ON d.user_id = s.user_id AND d.day = s.day '
        "WHERE s.user_id = %s AND s.method = %s AND d.google_rhr_bpm > 0 AND s.payload->>'value' IS NOT NULL",
        (user_id, METHOD)).fetchone()
    return (median_gap if pairs >= MIN_RHR_PAIRS else None), pairs


def load(conn, user_id: int) -> Optional[BaselineSeed]:
    """The user's seed, or None when none was saved (Recovery is then exactly as without this module)."""
    ranges, entered = read_ranges(conn, user_id)
    if not ranges:
        return None
    offset = rhr_offset(conn, user_id)[0] if 'rhr' in ranges else None
    return BaselineSeed(ranges, first_days(conn, user_id), entered, offset)


def save(conn, user_id: int, ranges: dict) -> None:
    """Saves the seed once; SeedLocked when one exists, ValueError for invalid ranges."""
    ranges = validate(ranges)
    with conn.transaction():
        # Serialises concurrent saves for this user, so two partial seeds cannot both land.
        conn.execute('SELECT 1 FROM users WHERE user_id = %s FOR UPDATE', (user_id,))
        if conn.execute("SELECT 1 FROM baselines WHERE user_id = %s AND source = 'manual' LIMIT 1",
                        (user_id,)).fetchone():
            raise SeedLocked()
        for metric, (low, high) in ranges.items():
            conn.execute("INSERT INTO baselines (user_id, metric, low, high, source) VALUES (%s, %s, %s, %s, 'manual')",
                         (user_id, metric, low, high))


def own_nights(conn, user_id: int, day: date) -> dict[str, int]:
    """Own readings of each metric inside Recovery's baseline window for `day` (what the seed blends with)."""
    from sleep_rhr import METHOD
    start, end = baseline_bounds(day)
    hrv, resp = conn.execute(
        'SELECT count(*) FILTER (WHERE hrv_ms > 0), count(*) FILTER (WHERE resp_bpm > 0) FROM daily_metrics '
        'WHERE user_id = %s AND day >= %s AND day <= %s', (user_id, start, end)).fetchone()
    rhr = conn.execute('SELECT count(*) FROM sleep_rhr WHERE user_id = %s AND method = %s AND day >= %s AND day <= %s',
                       (user_id, METHOD, start, end)).fetchone()[0]
    return {'hrv': hrv, 'rhr': rhr, 'respiratory_rate': resp}


def describe(conn, user_id: int, day: date) -> dict:
    """GET /api/baseline-seed: the saved ranges (read-only once saved), their conversion, and how much they count
    for `day`."""
    ranges, entered = read_ranges(conn, user_id)
    firsts = first_days(conn, user_id)
    offset, pairs = rhr_offset(conn, user_id)
    seed = BaselineSeed(ranges, firsts, entered, offset)
    start, end = baseline_bounds(day)
    metrics = {}
    for metric, (unit, low_limit, high_limit) in METRICS.items():
        saved = ranges.get(metric)
        used = saved is not None and seed.applies(metric)
        center, spread = seed.reference(metric) if used else (None, None)
        metrics[metric] = {
            'unit': unit, 'limits': [low_limit, high_limit],
            'low': saved[0] if saved else None, 'high': saved[1] if saved else None,
            'reference': None if not used else {
                'center': exp(center) if metric == 'hrv' else center,
                'spread': spread, 'scale': 'ln' if metric == 'hrv' else 'linear'},
            'pseudo_nights': len(seed.pseudo_days(metric, day)) if used else 0,
            'first_own_day': firsts[metric].isoformat() if firsts[metric] else None,
        }
    metrics['rhr']['method_offset'] = offset
    metrics['rhr']['method_pairs'] = pairs
    return {'saved': bool(ranges), 'locked': bool(ranges),
            'entered_at': entered.isoformat() if entered else None,
            'window': {'start': start.isoformat(), 'end': end.isoformat(), 'days': (end - start).days + 1},
            'own_nights': own_nights(conn, user_id, day), 'metrics': metrics,
            'notes': ('Pseudo-nights fill only the window days before your first own reading; once Recovery\'s '
                      '60-day window starts after that day the seed has no effect. Skin temperature is not seeded: '
                      'the Fitbit app shows it as a variation, while Recovery compares absolute nightly temperatures. The resting-HR '
                      f'range is moved onto our sleep resting HR by your own days with both (needs {MIN_RHR_PAIRS}).')}
