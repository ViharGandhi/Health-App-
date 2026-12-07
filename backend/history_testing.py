"""A deterministic 70-day Postgres history for endpoint tests (tests only).

Nightly staged main sleeps (two nights missing), some naps, daily HRV / breathing / skin temperature,
sleep resting HR, workouts, daily step totals, and minute heart rate plus per-minute steps over the last
14 days. Written through the sync Writer, as a real sync stores it.
"""
from __future__ import annotations

import random
from datetime import date, timedelta

from sleep_rhr import METHOD
from sync import samples
from sync.client import TimeWindow
from sync.sync import Job, Writer
from sync.time import local_midnight
from sync_testing import TZ, daily_point, exercise_point, rollup_point, sleep_point

END = date(2026, 11, 20)
DAYS = [END - timedelta(days=69 - i) for i in range(70)]
OFFSET_S = 19800
HR_DAYS = 14
MISSING_NIGHTS = {DAYS[20], DAYS[55]}
NAP_DAYS = {d for i, d in enumerate(DAYS) if i % 5 == 2}
RUN_DAYS = {d for i, d in enumerate(DAYS) if i % 3 == 0}


def lm(day: date) -> int:
    return local_midnight(day.isoformat(), TZ)


def night(day: date, i: int) -> tuple[int, int]:
    """The main sleep ending on `day`: bed near 23:00 the evening before, wake near 06:45."""
    rng = random.Random(i * 7919)
    return lm(day) - 3600 + rng.randint(-50, 50) * 60, lm(day) + 6 * 3600 + 2700 + rng.randint(-60, 60) * 60


def build(pg, user: int) -> None:
    rng = random.Random(20261120)
    w = Writer(TZ, user)
    win = TimeWindow(lm(DAYS[0]) - 3 * 86400, lm(END) + 3 * 86400)
    sleeps, daily = [], {'daily-heart-rate-variability': [], 'daily-respiratory-rate': [],
                         'daily-sleep-temperature-derivations': []}
    for i, day in enumerate(DAYS):
        ds = day.isoformat()
        if day not in MISSING_NIGHTS:
            start, end = night(day, i)
            q = (end - start) // 8
            stages = [('LIGHT', start, start + 2 * q), ('DEEP', start + 2 * q, start + 3 * q),
                      ('LIGHT', start + 3 * q, start + 5 * q), ('AWAKE', start + 5 * q, start + 5 * q + 600),
                      ('REM', start + 5 * q + 600, start + 7 * q), ('LIGHT', start + 7 * q, end)]
            sleeps.append(sleep_point(f'users/1/dataTypes/sleep/dataPoints/n{i}', start, end, main=True, stages=stages))
        if day in NAP_DAYS:
            sleeps.append(sleep_point(f'users/1/dataTypes/sleep/dataPoints/nap{i}', lm(day) + 14 * 3600,
                                      lm(day) + 14 * 3600 + 2400, nap=True, asleep=35))
        daily['daily-heart-rate-variability'].append(daily_point(
            'dailyHeartRateVariability', ds, averageHeartRateVariabilityMilliseconds=round(rng.gauss(42, 5), 1),
            deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds=round(rng.gauss(50, 6), 1)))
        daily['daily-respiratory-rate'].append(daily_point('dailyRespiratoryRate', ds,
                                                           breathsPerMinute=round(rng.gauss(14.5, .4), 2)))
        daily['daily-sleep-temperature-derivations'].append(daily_point(
            'dailySleepTemperatureDerivations', ds, nightlyTemperatureCelsius=round(rng.gauss(33.2, .2), 2),
            baselineTemperatureCelsius=33.2, relativeNightlyStddev30dCelsius=0.2))
    for type_id, points in daily.items():
        w.write(pg, Job(type_id, 'daily', type_id), points, win)
    sleeps.sort(key=lambda p: p['sleep']['interval']['startTime'])
    w.write(pg, Job('sleep', 'sleep', 'sleep'), sleeps, win)
    exercises = [exercise_point(f'users/1/dataTypes/exercise/dataPoints/run{i}', lm(d) + 18 * 3600, lm(d) + 18 * 3600 + 2700)
                 for i, d in enumerate(DAYS) if d in RUN_DAYS]
    w.write(pg, Job('exercise', 'exercise', 'exercise'), exercises, win)
    w.write(pg, Job('steps-daily', 'rollup', 'steps'),
            [rollup_point('steps', d.isoformat(), countSum=str(5000 + (i * 977) % 6000)) for i, d in enumerate(DAYS)], win)
    for i, day in enumerate(DAYS):
        if day not in MISSING_NIGHTS:
            pg.execute('INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) '
                       "VALUES (%s, %s, %s, %s, %s, now())",
                       (user, day, f'users/1/dataTypes/sleep/dataPoints/n{i}', METHOD,
                        '{"value": %.1f}' % (52 + (i * 37) % 7)))
    # Minute heart rate and steps over the last HR_DAYS days (to 15:00 on END).
    hr, steps = {}, {}
    nights = [night(d, DAYS.index(d)) for d in DAYS if d not in MISSING_NIGHTS]
    first = lm(DAYS[-HR_DAYS])
    for ts in range(first, lm(END) + 15 * 3600, 60):
        local_min = (ts - lm(DAYS[0])) // 60 % 1440
        day = DAYS[(ts - lm(DAYS[0])) // 86400]
        if 10 * 60 <= local_min < 12 * 60 and day.day % 4 == 0:
            continue  # off-wrist
        asleep = any(a <= ts < b for a, b in nights)
        running = day in RUN_DAYS and 18 * 60 <= local_min < 18 * 60 + 45
        walking = 8 * 60 <= local_min < 8 * 60 + 20 or 13 * 60 + 5 <= local_min < 13 * 60 + 15
        base = 54 if asleep else 150 if running else 98 if walking else 66 + 8 * (local_min // 60 in (15, 16))
        hr[ts] = (base + (ts // 60 * 13) % 7, OFFSET_S // 60)
        if running or walking:
            steps[ts] = 150 if running else 90
    w.write_hr(pg, hr, TimeWindow(first, lm(END) + 86400))
    samples.merge_samples(pg, 'steps', user, first, lm(END) + 86400, steps, 'max')
