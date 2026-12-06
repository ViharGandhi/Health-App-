"""Google Health API v4 data types the sync reads.

Ported from pulse src/server/sources/google/catalogue.ts (https://github.com/adityaongit/pulse,
PolyForm Noncommercial 1.0.0). Pulse's note: "Copied from Hælan's catalogue.ts (AGPL-3.0) and
its probe findings (field-map.md, rollup-methods.md); see docs/data-notes.md. Unconfirmed on the
Fitbit Air."

One type wears three casings: kebab in the URL path (the key here), snake in the filter
(`daily_resting_heart_rate.date`), camel in the response body (`dailyRestingHeartRate`).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal, Optional

# The filterable member differs per type, and Google does not document it. A wrong member is a 400.
FilterMember = Literal[
    'date',  # civil date in TZ
    'sample_time.physical_time',
    'interval.start_time',
    'interval.end_time',
    'interval.civil_start_time',  # civil datetime in TZ, no offset
]


@dataclass(frozen=True)
class DataType:
    # Member that `:list` filters on; None when the type answers only rollups.
    member: Optional[str]
    # Longest window one request may cover, in local days (list window or dailyRollUp range).
    max_days: int
    # `pageSize` sent on `:list`. The API may cap a page lower (Hælan saw 5,000 for heart-rate).
    page_size: int
    # Answers `:dailyRollUp` (POST, civil range, no pagination).
    daily_roll_up: bool


PAGE = 10_000
_daily = DataType(member='date', max_days=90, page_size=PAGE, daily_roll_up=False)
_sample = DataType(member='sample_time.physical_time', max_days=90, page_size=PAGE, daily_roll_up=False)
_rollup = DataType(member=None, max_days=14, page_size=PAGE, daily_roll_up=True)

DATA_TYPES: dict[str, DataType] = {
    # list for the nightly value; dailyRollUp for Google's personal range (restingHeartRatePersonalRange,
    # heartRateVariabilityPersonalRange), which the dailyRollUp reference returns "by default" for these types.
    'daily-heart-rate-variability': replace(_daily, daily_roll_up=True),
    'daily-resting-heart-rate': replace(_daily, daily_roll_up=True),
    # The day's Karvonen zone bounds (LIGHT, MODERATE, VIGOROUS, PEAK).
    'daily-heart-rate-zones': _daily,
    'daily-respiratory-rate': _daily,
    'daily-sleep-temperature-derivations': _daily,
    'daily-oxygen-saturation': _daily,
    'daily-vo2-max': _daily,
    'run-vo2-max': _sample,
    'vo2-max': _sample,  # listed so the probe can say which VO2max types the band populates
    'weight': _sample,
    'body-fat': _sample,
    # A night is windowed by when it ends: a window on bed time drops the night that crosses it.
    'sleep': DataType(member='interval.end_time', max_days=90, page_size=25, daily_roll_up=False),
    'exercise': DataType(member='interval.civil_start_time', max_days=90, page_size=25, daily_roll_up=False),
    # list for the band's samples; dailyRollUp for the all-source daily average (an extra metric).
    'heart-rate': replace(_sample, max_days=14, daily_roll_up=True),
    # dailyRollUp gives Google's merged, worn-only daily total; list gives per-minute counts for movement gating.
    'steps': DataType(member='interval.start_time', max_days=14, page_size=PAGE, daily_roll_up=True),
    'total-calories': DataType(member=None, max_days=14, page_size=PAGE, daily_roll_up=True),
    # All-day time per zone (Pulse Age's activity terms).
    'time-in-heart-rate-zone': _rollup,
    # Shown as extra metrics: daily roll-ups only, value paths from the RollupValue docs.
    'distance': _rollup,
    'floors': _rollup,
    'altitude': _rollup,
    'active-zone-minutes': _rollup,
    'active-minutes': _rollup,
    'active-energy-burned': _rollup,
    'sedentary-period': _rollup,
    # dailyRollUp for the day's totals (every app); list for each entry, for Journal › Log.
    # Only civil start time filters these: start_time, end_time and civil_end_time answer INVALID_DATA_POINT_FILTER
    # (checked on a real account, 2026-10-09).
    'hydration-log': replace(_rollup, member='interval.civil_start_time'),
    'nutrition-log': replace(_rollup, member='interval.civil_start_time'),
    'blood-glucose': _rollup,
    'core-body-temperature': _rollup,
    'swim-lengths-data': _rollup,
    # Heart-rhythm records and height: rare points, listed by time.
    # ECG filters on start time with `>=` only (build_filter), so one window covers the whole range.
    'electrocardiogram': DataType(member='interval.start_time', max_days=3650, page_size=25, daily_roll_up=False),
    # Sessions other than sleep and ECG filter on civil start time.
    'irregular-rhythm-notification': DataType(member='interval.civil_start_time', max_days=90, page_size=25, daily_roll_up=False),
    'height': _sample,
    # Ojas addition: 5-minute HRV windows, listed per main sleep (Recovery's night_hrv_windows).
    'heart-rate-variability': _sample,
    # Ojas addition: activity-level intervals for our stress monitor (14-day lookback). The old client
    # filtered this type on civil start time.
    'activity-level': DataType(member='interval.civil_start_time', max_days=14, page_size=PAGE, daily_roll_up=False),
}

DATA_TYPE_IDS = list(DATA_TYPES)
