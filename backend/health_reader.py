"""Google-shaped health data parsers, independent of where the points are stored.

`HealthReader` turns Google Health API v4 data points (the shapes the sync stores verbatim or rebuilds) into the
values our scores use. Subclasses supply the data access: `_points(data_type, filter_expr, *, reconcile=True)`
returns the points matching a Google filter expression, and `get_daily_steps(start, end)` the daily step totals.
`reconcile` only says which Google call produced the points originally; storage-backed readers ignore it.
This module never talks to Google or to a database.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sleep_selection import main_sleep_key
from validity import sleep_duration, valid_metric
from provider_payload import payload_boundary


def clock(value: str) -> str:
    """A filter bound or point time as naive UTC (or naive wall time without an offset), microsecond ISO."""
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp.isoformat(timespec='microseconds')


def _camel(value: str) -> str:
    words = value.split('_')
    return words[0] + ''.join(w.title() for w in words[1:])


def point_clock(point: dict, field: str) -> str | None:
    """Read JSON observation times, including Google's synthetic civil filters."""
    try:
        parts = field.split('.')
        value = point
        for part in parts[:-1]:
            value = value[_camel(part)]
        last = parts[-1]
        if last in ('civil_end_time', 'civil_start_time'):
            prefix = 'end' if last == 'civil_end_time' else 'start'
            instant = datetime.fromisoformat(value[prefix + 'Time'].replace('Z', '+00:00'))
            offset = float(value.get(prefix + 'UtcOffset', '0s').removesuffix('s'))
            return clock((instant.astimezone(timezone.utc).replace(tzinfo=None) + timedelta(seconds=offset)).isoformat())
        item = value[_camel(last)]
        if isinstance(item, str):
            return clock(item)
        day = item if last == 'date' else item['date']
        tod = {} if last == 'date' else item.get('time', {})
        return clock(datetime(day['year'], day['month'], day['day'], tod.get('hours', 0),
                              tod.get('minutes', 0), tod.get('seconds', 0),
                              tod.get('nanos', 0) // 1000).isoformat())
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def _day_filter(field: str, start: date, end: date) -> str:
    """Build an inclusive local-date range with an exclusive upper bound."""
    return (f'{field} >= "{start.isoformat()}" AND '
            f'{field} < "{(end + timedelta(days=1)).isoformat()}"')


@payload_boundary
def _local_datetime(value: str, offset: str, *, preserve_offset: bool = False) -> datetime:
    """Return wall-clock time in the offset supplied by Google."""
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError('Physical timestamps must include a UTC offset')
    seconds = float(offset.removesuffix("s")) if offset else 0.0
    local = instant.astimezone(timezone(timedelta(seconds=seconds)))
    return local if preserve_offset else local.replace(tzinfo=None)


@payload_boundary
def _google_date(value: dict) -> date:
    return date(value["year"], value["month"], value["day"])


def _valid_sleep_summary(summary) -> bool:
    if not isinstance(summary, dict):
        return False
    try:
        for key in ('minutesAsleep', 'minutesAwake', 'minutesInSleepPeriod',
                    'minutesToFallAsleep', 'minutesAfterWakeUp'):
            if key in summary and not (key == 'minutesAsleep' and summary[key] is None):
                if isinstance(summary[key], bool) or not sleep_duration(float(summary[key]), unit='minutes'):
                    return False
        stages = summary.get('stagesSummary', [])
        if not isinstance(stages, list):
            return False
        for stage in stages:
            if not isinstance(stage, dict) or not isinstance(stage.get('type'), str):
                return False
            if isinstance(stage.get('minutes'), bool) or not sleep_duration(float(stage['minutes']), unit='minutes'):
                return False
            if isinstance(stage.get('count'), bool):
                return False
            count = float(stage.get('count', 0))
            if not math.isfinite(count) or count < 0 or not count.is_integer():
                return False
    except (ValueError, TypeError, KeyError, OverflowError):
        return False
    return True


class HealthReader:
    """The read interface every score uses; see the module note for what subclasses provide."""

    async def _points(self, data_type: str, filter_expr: str, *, reconcile: bool = True) -> list[dict]:
        raise NotImplementedError

    async def get_daily_steps(self, start: date, end: date) -> dict[date, int]:
        raise NotImplementedError

    async def get_sleep_stage_points(self, start: date | None, end: date) -> list[dict]:
        """List identifiable sleep sessions, preserving their IDs."""
        field = "sleep.interval.civil_end_time"
        expr = (_day_filter(field, start, end) if start else
                f'{field} < "{(end + timedelta(days=1)).isoformat()}"')
        return await self._points("sleep", expr, reconcile=False)

    async def get_activity_level_points(self, start: date, end: date) -> list[dict]:
        """Recorded activity intervals; unknown or absent levels stay unknown."""
        return await self._points('activity-level', _day_filter('activity_level.interval.civil_start_time', start, end))

    async def get_sleep_heart_rate_points(self, start: datetime, end: datetime) -> list[dict]:
        """Raw timestamped BPM for one sleep, including sleeps spanning midnight/DST."""
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            raise ValueError("Require an ordered, timezone-aware sleep interval")
        start_text = start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        end_text = end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return await self._points("heart-rate", (
            f'heart_rate.sample_time.physical_time >= "{start_text}" AND '
            f'heart_rate.sample_time.physical_time < "{end_text}"'
        ))

    @payload_boundary
    async def get_daily_hrv(self, target_date: date) -> Optional[float]:
        points = await self._points(
            "daily-heart-rate-variability",
            _day_filter("daily_heart_rate_variability.date", target_date, target_date),
        )
        for point in points:
            metric = point.get("dailyHeartRateVariability", {})
            if "averageHeartRateVariabilityMilliseconds" in metric:
                value = metric["averageHeartRateVariabilityMilliseconds"]
                return float(value) if not isinstance(value, bool) and valid_metric('hrv', float(value)) else None
        return None

    @payload_boundary
    async def get_deep_sleep_hrv(self, target_date: date) -> Optional[float]:
        points = await self._points(
            "daily-heart-rate-variability",
            _day_filter("daily_heart_rate_variability.date", target_date, target_date),
        )
        for point in points:
            value = point.get("dailyHeartRateVariability", {}).get(
                "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds"
            )
            if value is not None:
                return float(value) if not isinstance(value, bool) and valid_metric('deep_sleep_hrv', float(value)) else None
        return None

    @payload_boundary
    async def get_resting_heart_rate(self, target_date: date) -> Optional[float]:
        points = await self._points(
            "daily-resting-heart-rate",
            _day_filter("daily_resting_heart_rate.date", target_date, target_date),
        )
        for point in points:
            metric = point.get("dailyRestingHeartRate", {})
            if "beatsPerMinute" in metric:
                value = metric["beatsPerMinute"]
                return float(value) if not isinstance(value, bool) and valid_metric('rhr', float(value)) else None
        return None

    @payload_boundary
    async def get_hrv_history(self, days: int = 14) -> list[float]:
        # Exclude today: the observation being scored cannot set its own baseline.
        end = date.today() - timedelta(days=1)
        start = end - timedelta(days=days - 1)
        points = await self._points(
            "daily-heart-rate-variability",
            _day_filter("daily_heart_rate_variability.date", start, end),
        )
        dated = []
        for point in points:
            metric = point.get("dailyHeartRateVariability", {})
            value = metric.get("averageHeartRateVariabilityMilliseconds")
            if value is not None and not isinstance(value, bool) and valid_metric('hrv', float(value)):
                dated.append((_google_date(metric["date"]), float(value)))
        return [value for _, value in sorted(dated)]

    @payload_boundary
    async def get_health_history(self, start: date, end: date, metrics: tuple[str, ...] | None = None) -> dict[str, list[dict]]:
        """Fetch dated Fitbit Air summaries; optional API fields stay absent."""
        specs = {
            "hrv": ("daily-heart-rate-variability", "dailyHeartRateVariability", "averageHeartRateVariabilityMilliseconds"),
            "deep_sleep_hrv": ("daily-heart-rate-variability", "dailyHeartRateVariability", "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds"),
            "nrem_hr": ("daily-heart-rate-variability", "dailyHeartRateVariability", "nonRemHeartRateBeatsPerMinute"),
            "rhr": ("daily-resting-heart-rate", "dailyRestingHeartRate", "beatsPerMinute"),
            "spo2": ("daily-oxygen-saturation", "dailyOxygenSaturation", "averagePercentage"),
            "respiratory_rate": ("daily-respiratory-rate", "dailyRespiratoryRate", "breathsPerMinute"),
            "skin_temperature": ("daily-sleep-temperature-derivations", "dailySleepTemperatureDerivations", "nightlyTemperatureCelsius"),
            "vo2_max": ("daily-vo2-max", "dailyVo2Max", "vo2Max"),
        }
        history: dict[str, list[dict]] = {}
        fetched: dict[str, list[dict]] = {}
        for key, (data_type, field, value_field) in specs.items():
            if metrics is not None and key not in metrics:
                continue
            if data_type not in fetched:
                fetched[data_type] = await self._points(data_type, _day_filter(f"{data_type.replace('-', '_')}.date", start, end))
            dated = {}
            for point in fetched[data_type]:
                metric = point.get(field, {})
                value = metric.get(value_field)
                if not metric.get("date") or value is None:
                    continue
                day = _google_date(metric["date"])
                if start <= day <= end:
                    dated[day.isoformat()] = {
                        "date": day.isoformat(), "value": value if isinstance(value, bool) else float(value),
                        "estimated": metric.get("estimated") if key == "vo2_max" else None,
                        "method": metric.get("dailyRestingHeartRateMetadata", {}).get("calculationMethod") if key == "rhr" else None,
                    }
            history[key] = [dated[day] for day in sorted(dated)]
        return history

    @payload_boundary
    async def get_intraday_heart_rate(self, target_date: date, end_date: date | None = None, *, preserve_offset: bool = False) -> list[tuple[datetime, float]]:
        points = await self._points(
            "heart-rate",
            _day_filter("heart_rate.sample_time.civil_time", target_date, end_date or target_date),
        )
        samples = []
        for point in points:
            metric = point.get("heartRate", {})
            clock = metric.get("sampleTime", {})
            if clock.get("physicalTime") and metric.get("beatsPerMinute") is not None:
                if isinstance(metric['beatsPerMinute'], bool):
                    raise ValueError('Heart rate must be numeric')
                samples.append((
                    _local_datetime(clock["physicalTime"], clock.get("utcOffset", "0s"), preserve_offset=preserve_offset),
                    float(metric["beatsPerMinute"]),
                ))
        return sorted(samples)

    async def get_sleep_stress_points(self, start: date, end: date) -> tuple[list[dict], list[dict], list[dict]]:
        """Fetch paginated sleep, sample RMSSD, and sample HR for overnight scoring."""
        sample_start = f"{(start - timedelta(days=1)).isoformat()}T00:00:00Z"
        sample_end = f"{(end + timedelta(days=2)).isoformat()}T00:00:00Z"
        def sample_filter(field: str) -> str:
            return f'{field} >= "{sample_start}" AND {field} < "{sample_end}"'

        sleep = await self.get_sleep_stage_points(start, end)
        hrv = await self._points("heart-rate-variability", sample_filter(
            "heart_rate_variability.sample_time.physical_time"))
        hr = await self._points("heart-rate", sample_filter("heart_rate.sample_time.physical_time"))
        return sleep, hrv, hr

    @payload_boundary
    async def get_workout_sessions(self, target_date: date, end_date: date | None = None, *, preserve_offset: bool = False) -> list[dict]:
        points = await self._points(
            "exercise",
            _day_filter("exercise.interval.civil_start_time", target_date, end_date or target_date),
        )
        sessions = []
        for point in points:
            exercise = point.get("exercise", {})
            interval = exercise.get("interval", {})
            if interval.get("startTime") and interval.get("endTime"):
                sessions.append({
                    "start": _local_datetime(interval["startTime"], interval.get("startUtcOffset", "0s"), preserve_offset=preserve_offset),
                    "end": _local_datetime(interval["endTime"], interval.get("endUtcOffset", "0s"), preserve_offset=preserve_offset),
                    "activity_name": exercise.get("displayName") or exercise.get("exerciseType", "Workout"),
                    "exercise_type": exercise.get("exerciseType"),
                    "active_minutes": float(exercise["activeDuration"].removesuffix("s")) / 60 if exercise.get("activeDuration") else
                        (datetime.fromisoformat(interval["endTime"].replace("Z", "+00:00")) -
                         datetime.fromisoformat(interval["startTime"].replace("Z", "+00:00"))).total_seconds() / 60,
                })
        return sessions

    @payload_boundary
    async def _sleep_records(self, start: date, end: date) -> list[dict]:
        points = await self._points(
            "sleep", _day_filter("sleep.interval.civil_end_time", start, end)
        )
        records = []
        for point in points:
            sleep = point.get("sleep", {})
            interval = sleep.get("interval", {})
            metadata = sleep.get("metadata", {})
            if metadata.get("nap") or not interval.get("startTime") or not interval.get("endTime"):
                continue
            start_dt = _local_datetime(interval["startTime"], interval.get("startUtcOffset", "0s"))
            end_dt = _local_datetime(interval["endTime"], interval.get("endUtcOffset", "0s"))
            summary = sleep.get("summary", {})
            summary_valid = _valid_sleep_summary(summary)
            if not summary_valid:
                summary = {}
            onset = start_dt + timedelta(minutes=float(summary.get("minutesToFallAsleep", 0)))
            wake = end_dt - timedelta(minutes=float(summary.get("minutesAfterWakeUp", 0)))
            physical_start = datetime.fromisoformat(interval["startTime"].replace("Z", "+00:00"))
            physical_end = datetime.fromisoformat(interval["endTime"].replace("Z", "+00:00"))
            if (physical_start + timedelta(minutes=float(summary.get('minutesToFallAsleep', 0)))
                    >= physical_end - timedelta(minutes=float(summary.get('minutesAfterWakeUp', 0)))):
                continue
            stage_totals = {s["type"]: float(s["minutes"]) * 60 for s in summary.get("stagesSummary", [])}
            awake_count = sum(int(s.get("count", 0)) for s in summary.get("stagesSummary", []) if s.get("type") == "AWAKE")
            asleep_minutes = float(summary.get("minutesAsleep") or 0)
            duration_available = (summary_valid and summary.get("minutesAsleep") is not None and metadata.get("processed") is not False
                                  and physical_start.tzinfo is not None and physical_end.tzinfo is not None
                                  and physical_end <= datetime.now(timezone.utc) and math.isfinite(asleep_minutes)
                                  and sleep_duration((physical_end - physical_start).total_seconds())
                                  and 0 <= asleep_minutes <= (physical_end - physical_start).total_seconds() / 60)
            records.append({
                'sleep_id': point.get('name') or metadata.get('externalId') or f'sleep-{physical_end.isoformat()}',
                'physical_start': physical_start, 'physical_end': physical_end,
                "date": end_dt.date(), "sleep_start_time": start_dt, "sleep_end_time": end_dt,
                "sleep_onset_time": onset, "wake_up_time": wake,
                "main_sleep": metadata.get("mainSleep"),
                "total_duration": asleep_minutes * 60,
                "sleep_duration_available": duration_available,
                "stage_breakdown_available": bool(summary.get('stagesSummary')),
                "restfulness_available": summary.get('minutesAwake') is not None,
                "deep_sleep_duration": stage_totals.get("DEEP", 0.0),
                "rem_sleep_duration": stage_totals.get("REM", 0.0),
                "core_sleep_duration": stage_totals.get("LIGHT", 0.0),
                "awake_duration": float(summary.get("minutesAwake", 0)) * 60,
                "in_bed_duration": float(summary.get("minutesInSleepPeriod", 0)) * 60,
                "interruption_count": awake_count,
                "sleep_latency_seconds": float(summary["minutesToFallAsleep"]) * 60 if "minutesToFallAsleep" in summary else None,
                "nap_duration_seconds": 0.0,
                # These metrics are separate API data types, not fields on a sleep session.
                "sleeping_hrv": None, "sleeping_hr": None, "waking_hr": None,
            })
        # Use Fitbit's main-sleep designation; only fall back for older records without it.
        by_date: dict[date, list[dict]] = {}
        for record in records:
            by_date.setdefault(record["date"], []).append(record)
        selected = []
        for day in sorted(by_date):
            sessions = by_date[day]
            candidates = [(main_sleep_key(record['main_sleep'], record['physical_start'], record['physical_end'], record['sleep_id']), record)
                          for record in sessions]
            candidates = [(key, record) for key, record in candidates if key is not None]
            if candidates:
                selected.append(max(candidates, key=lambda item: item[0])[1])
        return selected

    async def get_sleep_need_history(self, start: date, end: date) -> dict[date, float | None]:
        records = await self._sleep_records(start, end)
        return {record["date"]: record["total_duration"] / 60 if record["sleep_duration_available"] else None
                for record in records if start <= record["date"] <= end}

    @payload_boundary
    async def get_nap_minutes_history(self, start: date, end: date) -> dict[date, float]:
        points = await self._points("sleep", _day_filter("sleep.interval.civil_end_time", start, end))
        naps = {}
        now = datetime.now(timezone.utc)
        for point in points:
            sleep = point.get("sleep", {})
            metadata, summary = sleep.get("metadata", {}), sleep.get("summary", {})
            interval = sleep.get("interval", {})
            if not metadata.get("nap") or metadata.get("processed") is False or summary.get("minutesAsleep") is None:
                continue
            if not interval.get("startTime") or not interval.get("endTime"):
                continue
            left = datetime.fromisoformat(interval["startTime"].replace("Z", "+00:00"))
            right = datetime.fromisoformat(interval["endTime"].replace("Z", "+00:00"))
            minutes = float(summary["minutesAsleep"])
            if left.tzinfo is None or right.tzinfo is None or right > now or not 0 <= minutes <= (right - left).total_seconds() / 60 or not math.isfinite(minutes):
                continue
            day = _local_datetime(interval["endTime"], interval.get("endUtcOffset", "0s")).date()
            if start <= day <= end:
                naps[point.get("name") or (interval["startTime"], interval["endTime"])] = (day, minutes)
        totals = {}
        for day, minutes in naps.values():
            totals[day] = totals.get(day, 0.0) + minutes
        return totals

    async def get_sleep_session(self, target_date: date) -> Optional[dict]:
        records = await self._sleep_records(target_date, target_date)
        return records[0] if records else None

    async def get_sleep_history_nights(self, days: int = 4, end_date: date | None = None) -> list[dict]:
        end = end_date or date.today()
        records = await self._sleep_records(end - timedelta(days=days - 1), end)
        return [{"date": r["date"], "bed_time": r["sleep_start_time"],
                 "wake_time": r["sleep_end_time"]} for r in records]

    async def get_sleep_efficiency_history(self, days: int = 7) -> list[dict]:
        records = await self._sleep_records(date.today() - timedelta(days=days - 1), date.today())
        return [{
            "date": r["date"],
            "time_asleep_minutes": r["total_duration"] / 60,
            "time_in_bed_minutes": r["in_bed_duration"] / 60,
            "awake_minutes": r["awake_duration"] / 60,
            "start_time": r["sleep_start_time"], "end_time": r["sleep_end_time"],
        } for r in records]

    async def get_sleep_trend_history(self, start: date, end: date) -> list[dict]:
        records = await self._sleep_records(start, end)
        return [{
            "date": record["date"],
            "bed_time": record["sleep_start_time"],
            "wake_time": record["sleep_end_time"],
            "time_asleep_minutes": record["total_duration"] / 60,
            "time_in_bed_minutes": record["in_bed_duration"] / 60,
        } for record in records]

    async def get_main_sleep_timing_history(self, start: date, end: date) -> list[dict]:
        records = await self._sleep_records(start, end)
        return [{
            "date": record["date"],
            "bed_time": record["sleep_onset_time"],
            "wake_time": record["wake_up_time"],
        } for record in records]
