"""Pure baseline-relative Recovery estimate for connected daily Fitbit summaries."""

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from math import erf, isfinite, log, sqrt
from statistics import mean
from typing import Sequence
from validity import positive, valid_metric, resting_hr, finite_median as median


BASELINE_DAYS = 60
EXCLUDE_RECENT_DAYS = 7
RECENT_WINDOW = 7
MIN_BASELINE_DAYS = 14
MIN_RECENT_NIGHTS = 4
# Last night leads; the prior week steadies one noisy reading (Plews 2012; Altini).
W_RECENT = 0.4
W_TODAY = 0.6
W_HRV = 0.6
W_RHR = 0.4
HRV_SIGMA_FLOOR = 0.05
RHR_SD_FLOOR = 1.0
Z_CLIP = 3.0
# HRV far above normal is not reliably better (parasympathetic saturation, artefacts).
Z_HRV_HIGH = 1.5
SLEEP_OK_THRESHOLD = 0.85
SLEEP_RANGE = 0.25
SLEEP_MAX_PENALTY = 0.5
ZONE_BAND = 0.5
MIN_SLEEP_MIN = 180
ILLNESS_Z_CAP = -0.5
# Temperature-led flag: temp > 2.5 robust SD, or temp and breathing both > 1.5.
# With real Fitbit Air noise this keeps false alarms near 1.5% of normal days
# (validation/fitbit_air/illness_rules.py); "either > 2 SD" gave 5.5%.
ILLNESS_TEMP_SD = 2.5
ILLNESS_PAIR_SD = 1.5
# Spread of the HRV/RHR composite on ordinary days with a full reference: 0.68,
# stable for low to high Fitbit Air noise and for HRV alone (0.70). Dividing by it
# makes the percent read as "better than X% of your usual mornings".
# Measured by validation/fitbit_air/recovery_check.py.
Z_SCALE = 0.68
CONFIDENCE_HIGH_BASELINE = 45
# A nightly HRV median from under 3 hours of 5-minute windows errs by 0.07+ ln units,
# over 60% of normal night-to-night variation (validation/fitbit_air), so last night's
# HRV is set aside and the past week's is used instead.
MIN_HRV_WINDOWS = 36
CONFIDENCE_MED_BASELINE = 28


def robust(values: Sequence[float], sd_floor: float) -> tuple[float, float]:
    center = median(values)
    return center, max(1.4826 * median(abs(value - center) for value in values), sd_floor)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass(frozen=True)
class RecoveryEstimate:
    status: str
    z: float | None
    percent: int | None
    zone: str | None
    confidence: str | None
    components: dict[str, float | None]
    sleep_context: dict[str, float | None]
    baseline_days: int
    recent_nights: int
    rhr_baseline_days: int
    illness_flag: bool
    estimated: bool = True
    rejected_readings: dict[str, int] = field(default_factory=dict)
    data_quality_flag: bool = False


def calculate_recovery(
    baseline_hrv: Sequence[float], recent_hrv: Sequence[float],
    today_hrv: float | None = None, baseline_rhr: Sequence[float] = (),
    today_rhr: float | None = None, sleep_min: float | None = None,
    need_min: float | None = None, illness_flag: bool = False,
    age: int | None = None,
) -> RecoveryEstimate:
    baseline = [log(value) for value in baseline_hrv if positive(value)]
    recent = [log(value) for value in recent_hrv if positive(value)]
    rhr = [value for value in baseline_rhr if resting_hr(value, age) is not None]
    rejected = {'hrv_baseline': sum(not positive(v) for v in baseline_hrv),
                'hrv_recent': sum(not positive(v) for v in recent_hrv),
                'hrv_today': int(today_hrv is not None and not positive(today_hrv)),
                'rhr_baseline': len(baseline_rhr) - len(rhr),
                'rhr_today': int(today_rhr is not None and resting_hr(today_rhr, age) is None)}
    sleep_min = sleep_min if positive(sleep_min) and sleep_min >= MIN_SLEEP_MIN else None
    need_min = need_min if positive(need_min) else None
    performance = min(sleep_min / need_min, 1.0) if sleep_min is not None and need_min is not None else None
    context = {"sleep_min": sleep_min, "need_min": need_min, "performance": performance}
    sleep_adj = (-SLEEP_MAX_PENALTY * clamp((SLEEP_OK_THRESHOLD - performance) / SLEEP_RANGE, 0, 1)
                 if performance is not None else 0.0)
    counts = dict(baseline_days=len(baseline), recent_nights=len(recent),
                  rhr_baseline_days=len(rhr), illness_flag=illness_flag,
                  rejected_readings=rejected, data_quality_flag=any(rejected.values()))
    if len(baseline) < MIN_BASELINE_DAYS or len(recent) < MIN_RECENT_NIGHTS:
        return RecoveryEstimate("building_reference", None, None, None, None,
                                {"z_hrv": None, "z_rhr": None, "sleep_adj": sleep_adj}, context, **counts)

    mu, sigma = robust(baseline, HRV_SIGMA_FLOOR)
    recent_mean = mean(recent)
    signal = W_RECENT * recent_mean + W_TODAY * log(today_hrv) if positive(today_hrv) else recent_mean
    z_hrv_raw = (signal - mu) / sigma
    z_hrv = min(z_hrv_raw, Z_HRV_HIGH)
    z_rhr = None
    if resting_hr(today_rhr, age) is not None and len(rhr) >= MIN_BASELINE_DAYS:
        rmed, rsd = robust(rhr, RHR_SD_FLOOR)
        z_rhr = -(today_rhr - rmed) / rsd
    z_base = W_HRV * z_hrv + W_RHR * z_rhr if z_rhr is not None else z_hrv
    z = clamp(z_base / Z_SCALE + sleep_adj, -Z_CLIP, Z_CLIP)
    if illness_flag:
        z = min(z, ILLNESS_Z_CAP)
    zone = "below_normal" if z < -ZONE_BAND else "above_normal" if z > ZONE_BAND else "normal"
    confidence = confidence_label(len(baseline), len(recent), z_rhr is not None, performance is not None)
    # Low confidence (under four weeks of reference) still shows a percent, labelled as such.
    percent = round(100 * 0.5 * (1 + erf(z / sqrt(2))))
    # Classify and rescale before rounding; rounded z must not move a zone boundary.
    return RecoveryEstimate("ok", round(z, 2), percent, zone, confidence,
                            {"z_hrv": z_hrv, "z_hrv_raw": z_hrv_raw, "z_rhr": z_rhr, "sleep_adj": sleep_adj},
                            context, **counts)


def confidence_label(baseline_days: int, recent_nights: int, has_rhr: bool, has_sleep: bool) -> str:
    if baseline_days >= CONFIDENCE_HIGH_BASELINE and recent_nights >= 6 and has_rhr and has_sleep:
        return "high"
    if baseline_days >= CONFIDENCE_MED_BASELINE and recent_nights >= 5:
        return "medium"
    return "low"


def baseline_bounds(day: date) -> tuple[date, date]:
    end = day - timedelta(days=EXCLUDE_RECENT_DAYS + 1)
    return end - timedelta(days=BASELINE_DAYS - 1), end


def recovery_from_history(history: dict[str, list[dict]], day: date,
                          sleep_min: float | None = None, need_min: float | None = None,
                          age: int | None = None, today_hrv_windows: int | None = None,
                          seed=None) -> RecoveryEstimate:
    """Join reconciled local-date daily records without imputing or counting dates twice.

    The 180-minute exclusion applies to the supplied sleep modifier; daily RMSSD
    summaries have no duration/coverage field, so no historical coverage is inferred.
    Recent HRV uses the seven prior dates; today appears only in its 60% term.

    `seed` (baseline_seed.BaselineSeed, optional) adds the Fitbit app's ranges as pseudo-nights on baseline-window
    days before the user's first own reading. They can end "building_reference", but the reported reference counts
    and the confidence label are those of the user's own nights. Without a seed nothing here changes.
    """
    if seed is not None:
        own = recovery_from_history(history, day, sleep_min, need_min, age, today_hrv_windows)
        seeded = recovery_from_history(seed.augment(history, day), day, sleep_min, need_min, age, today_hrv_windows)
        if seeded.status != "ok":
            return own
        return replace(seeded, baseline_days=own.baseline_days, rhr_baseline_days=own.rhr_baseline_days,
                       confidence=confidence_label(own.baseline_days, own.recent_nights,
                                                   seeded.components["z_rhr"] is not None,
                                                   seeded.sleep_context["performance"] is not None))
    start, end = baseline_bounds(day)
    recent_start = day - timedelta(days=RECENT_WINDOW)
    points = {key: {date.fromisoformat(point["date"]): point for point in values}
              for key, values in history.items()}
    hrv = points.get("hrv", {})
    rhr = points.get("rhr", {})
    today_hrv = hrv.get(day, {}).get("value")
    thin_night = today_hrv_windows is not None and today_hrv_windows < MIN_HRV_WINDOWS
    if thin_night:
        today_hrv = None
    today_rhr = rhr.get(day, {}).get("value")
    method = rhr.get(day, {}).get("method")
    # Unreported/unspecified methods cannot establish that readings are comparable.
    known_method = method in ("WITH_SLEEP", "ONLY_WITH_AWAKE_DATA", "ASLEEP_TIME_WEIGHTED_V1")
    baseline_rhr = [point["value"] for when, point in rhr.items()
                    if start <= when <= end and known_method and point.get("method") == method]
    raised = {}
    for metric in ("respiratory_rate", "skin_temperature"):
        readings = points.get(metric, {})
        current = readings.get(day, {}).get("value")
        reference = [point["value"] for when, point in readings.items()
                     if start <= when <= end and positive(point.get("value"))]
        if positive(current) and len(reference) >= MIN_BASELINE_DAYS:
            center, spread = robust(reference, 0.0)
            # One-sided: only raised values count. Flat or short references stay unassessed.
            if spread > 0:
                raised[metric] = (current - center) / spread
    temp, breathing = raised.get("skin_temperature"), raised.get("respiratory_rate")
    illness_flag = temp is not None and (temp > ILLNESS_TEMP_SD or breathing is not None
                                         and temp > ILLNESS_PAIR_SD and breathing > ILLNESS_PAIR_SD)
    result = calculate_recovery(
        [point["value"] for when, point in hrv.items() if start <= when <= end],
        [point["value"] for when, point in hrv.items() if recent_start <= when < day],
        today_hrv, baseline_rhr, today_rhr if known_method else None,
        sleep_min, need_min, illness_flag, age,
    )
    rejected = dict(result.rejected_readings)
    rejected['hrv_today_low_coverage'] = int(thin_night)
    rejected['rhr_method'] = sum(start <= when <= end or when == day for when, point in rhr.items()
        if not known_method or point.get('method') != method)
    return replace(result, rejected_readings=rejected, data_quality_flag=any(rejected.values()))
