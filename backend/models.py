"""
models.py
=========
Pydantic request/response models for all API endpoints.
Shared between main.py and mock_data.py.
"""

from __future__ import annotations
from pydantic import BaseModel, Field, PrivateAttr, field_serializer
from math import floor
from typing import Optional, List, Dict, Literal
from datetime import datetime, date as date_type


# ──────────────────────────────────────────────────────────────────────────────
# Auth / Connection
# ──────────────────────────────────────────────────────────────────────────────

class AuthStatus(BaseModel):
    connected: bool
    user_email: Optional[str] = None
    user_name: Optional[str] = None
    is_mock: bool = True  # True when no real device is connected


# ──────────────────────────────────────────────────────────────────────────────
# Strain
# ──────────────────────────────────────────────────────────────────────────────

class ZoneMinutes(BaseModel):
    zone1: float = Field(0.0, description="Minutes in Zone 1 (50-60% MaxHR)")
    zone2: float = Field(0.0, description="Minutes in Zone 2 (60-70% MaxHR)")
    zone3: float = Field(0.0, description="Minutes in Zone 3 (70-80% MaxHR)")
    zone4: float = Field(0.0, description="Minutes in Zone 4 (80-90% MaxHR)")
    zone5: float = Field(0.0, description="Minutes in Zone 5 (at least 90% MaxHR)")


class WorkoutDetail(BaseModel):
    _raw_strain: Optional[float] = PrivateAttr(default=None)
    activity_name: str
    name: str
    exercise_type: Optional[str] = None
    start: datetime
    end: datetime
    duration_min: float
    strain: float = Field(description="Cardio strain on the 0–21 scale")
    load: float
    avg_hr: Optional[float] = None
    max_hr: Optional[float] = None
    zone_minutes: ZoneMinutes

    @field_serializer('strain', when_used='json')
    def display_strain(self, value):
        raw = self._raw_strain if self._raw_strain is not None else value
        return floor(raw * 10) / 10


class StrainResponse(BaseModel):
    _raw_strain: Optional[float] = PrivateAttr(default=None)
    date: str
    mode: Literal["connected", "demo"]
    day_window: dict
    strain: Optional[float]
    label: Optional[str]
    load: Optional[float]
    coverage: float
    low_coverage: bool
    calibrating: bool
    age_missing: bool
    params: dict
    analytics: dict
    suggested_workouts: List[dict] = []
    activity_zone_minutes: Optional[ZoneMinutes] = None
    sample_count: int = 0
    counted_minutes: float = 0
    score_21: Optional[float] = Field(description="Deprecated alias for strain")
    score_100: Optional[float] = Field(description="Deprecated: new absolute strain / 21 × 100; not capacity normalized")
    workout_strain: Optional[float] = Field(description="Deprecated name for summed workout TRIMP load, not additive scores")
    incidental_strain: Optional[float] = Field(description="Deprecated name for non-workout TRIMP load")
    zone_minutes: Optional[ZoneMinutes]
    workouts: List[WorkoutDetail] = []
    max_hr: Optional[float] = Field(description="Observed maximum cleaned HR; physiological HRmax is params.hr_max")
    peak_hr_sustained: Optional[float] = Field(None, description="Highest heart rate held for about one minute")
    hr_max_exceeded: bool = Field(False, description="The sustained peak is above params.hr_max; the setting may be too low")
    avg_hr: Optional[float] = None
    age_used: Optional[int] = None
    age_is_default: bool = False
    is_calibrating: bool = False
    is_mock: bool = True

    @field_serializer('strain', 'score_21', when_used='json')
    def display_strain(self, value):
        raw = self._raw_strain if self._raw_strain is not None else value
        return floor(raw * 10) / 10 if raw is not None else None


# ──────────────────────────────────────────────────────────────────────────────
# Recovery
# ──────────────────────────────────────────────────────────────────────────────

class RecoveryResponse(BaseModel):
    estimator: str = 'legacy_prototype'
    rejected_readings: Dict[str, int] = Field(default_factory=dict)
    data_quality_flag: bool = False
    score: Optional[float] = Field(description="Demo score or connected estimated percent; null when confidence is low or reference is insufficient")
    status: str = Field(description="Demo: green/yellow/red; dashboard comparisons: signals/calibrating; connected Recovery: building_reference/ok")
    z: Optional[float] = None
    percent: Optional[int] = None
    zone: Optional[str] = None
    confidence: Optional[str] = None
    estimated: Optional[bool] = None
    components: Optional[Dict[str, Optional[float]]] = None
    sleep_context: Optional[Dict[str, Optional[float]]] = None
    baseline_days: Optional[int] = None
    recent_nights: Optional[int] = None
    rhr_baseline_days: Optional[int] = None
    illness_flag: Optional[bool] = None
    status_reason: Optional[str] = None
    hrv_component: Optional[float] = None
    rhr_component: Optional[float] = None
    sleep_component: Optional[float] = None
    strain_component: Optional[float] = None
    acr_penalty: Optional[float] = None
    today_hrv: Optional[float] = None       # ms
    today_rhr: Optional[float] = None       # bpm
    hrv_baseline: Optional[float] = None    # ms
    rhr_baseline: Optional[float] = None    # bpm
    hrv_reference_count: int = 0
    rhr_reference_count: int = 0
    rhr_method: Optional[str] = None
    sleep_hours: Optional[float] = None
    sleep_efficiency_pct: Optional[float] = None
    training_recommendation: str
    is_calibrating: bool = False
    is_mock: bool = True

# ──────────────────────────────────────────────────────────────────────────────
# Sleep
# ──────────────────────────────────────────────────────────────────────────────

class SleepStages(BaseModel):
    deep_minutes: float
    rem_minutes: float
    core_minutes: float
    awake_minutes: float
    total_minutes: float


class SleepResponse(BaseModel):
    estimator: str = 'legacy_composite_sleep'
    components_available: Dict[str, bool] = Field(default_factory=dict)
    defaulted_components: Dict[str, float] = Field(default_factory=dict)
    component_coverage: float = 0.
    partial: bool = False
    status_reason: Optional[str] = None
    score: Optional[float] = Field(description="Sleep score 0–100; absent without a sleep-need estimate")
    sleep_need_hours: Optional[float]
    sleep_need: Optional[Dict[str, float]] = None
    tonight_sleep_need: Optional[Dict[str, float]] = None
    total_sleep_hours: float
    sleep_debt_hours: Optional[float]
    efficiency_pct: Optional[float]
    stages: SleepStages
    sleeping_hrv: Optional[float] = None
    deep_sleep_hrv: Optional[float] = None
    sleeping_hr: Optional[float] = None
    hrv_baseline: Optional[float] = None
    rhr_baseline: Optional[float] = None
    hrv_baseline_nights: int = 0
    rhr_baseline_nights: int = 0
    baseline_window_days: int = 60
    baseline_start: Optional[str] = None
    baseline_end: Optional[str] = None
    consistency_minutes: Optional[float] = None
    average_bed_time: Optional[str] = None
    average_wake_time: Optional[str] = None
    sleep_start: Optional[str] = None
    sleep_end: Optional[str] = None
    duration_score: Optional[float]
    stage_score: Optional[float]
    restfulness_score: float
    hr_dip_score: float
    waking_hr: Optional[float] = None
    waking_hr_date: Optional[str] = None
    waking_hr_sample_count: int = 0
    hr_dip_pct: Optional[float] = None
    is_mock: bool = True


class SleepTrendDay(BaseModel):
    date: str
    value: Optional[float] = None
    bed_time: Optional[str] = None
    wake_time: Optional[str] = None
    asleep_hours: Optional[float] = None
    in_bed_hours: Optional[float] = None
    bed_variability_minutes: Optional[float] = None
    wake_variability_minutes: Optional[float] = None


class SleepTrendResponse(BaseModel):
    estimator: str = 'pooled_sleep_efficiency'
    is_mock: bool
    timeframe: str
    range_start: str
    range_end: str
    average_value: Optional[float] = None
    recorded_nights: int
    scored_days: int
    days: List[SleepTrendDay]


class SleepConsistencyScorePoint(BaseModel):
    start_date: str
    end_date: str
    score: Optional[float] = None
    label: Optional[str] = None
    scored_days: int = 0
    drift_minutes: Optional[float] = Field(default=None, description="Weighted mean of available onset/wake drifts; weekly daily points only")


class SleepConsistencyScoreResponse(BaseModel):
    estimator: str = 'four_night_clock_consistency'
    is_mock: bool
    timeframe: str
    range_start: str
    range_end: str
    latest_sleep_date: Optional[str] = None
    latest_score: Optional[float] = None
    latest_label: Optional[str] = None
    latest_drift_minutes: Optional[float] = Field(default=None, description="Weighted mean drift, not the inverse of the nonlinear score")
    average_score: Optional[float] = None
    average_label: Optional[str] = None
    scored_days: int
    total_days: int
    previous_average_score: Optional[float] = None
    change_percentage_points: Optional[float] = None
    band_counts: Dict[str, int] = Field(default_factory=dict)
    y_axis_min: int = 0
    y_axis_max: int = 100
    guide_lines: List[int] = Field(default_factory=lambda: [90, 75, 50])
    points: List[SleepConsistencyScorePoint]


class SleepStressNightResponse(BaseModel):
    withheld_reason: Optional[str] = None
    anchor_verification: str = 'synthetic_or_caller_asserted'
    main_sleep_explicit: bool = True
    physical_duration_minutes: float = 0.
    alignment_verified: bool = True
    sleep_id: str
    night_date: str
    main_sleep: bool
    computed_at: str
    algo_version: str
    stressed_minutes: Optional[float] = None
    stressed_hours: Optional[float] = None
    stress_pct: Optional[float] = None
    valid_minutes: float
    asleep_minutes: float
    coverage: float
    confidence: str
    status: str
    nights_available: int
    baseline: dict
    peak_level: Optional[float] = None
    mean_level: Optional[float] = None
    hrv_only_minutes: Optional[float] = None
    episodes: list[dict]
    type_fallback: bool
    config_snapshot: dict


class SleepStressHistoryResponse(BaseModel):
    estimator: str = 'windowed_sleep_stress'
    is_mock: bool
    range_start: str
    range_end: str
    nights: List[SleepStressNightResponse]
    totals: List[dict]




# ──────────────────────────────────────────────────────────────────────────────
# Dashboard (all three in one call)
# ──────────────────────────────────────────────────────────────────────────────

class DashboardResponse(BaseModel):
    recovery: RecoveryResponse
    sleep: SleepResponse
    strain: StrainResponse
    date: str
    is_mock: bool = True


class HealthPoint(BaseModel):
    date: str
    value: Optional[float] = None
    baseline: Optional[float] = None
    estimated: Optional[bool] = None
    method: Optional[str] = None


class HeartRatePoint(BaseModel):
    time: str
    value: float


class LatestHeartRate(BaseModel):
    sample_time: str
    value: float


class HealthHeartRateResponse(BaseModel):
    date: str
    is_mock: bool
    heart_rate: List[HeartRatePoint]
    latest_heart_rate: Optional[LatestHeartRate] = None
    daily_average_bpm: Optional[float] = None
    daily_sample_count: int = 0


class HealthResponse(BaseModel):
    date: str
    timeframe: str
    range_start: str
    range_end: str
    previous_range_start: str
    previous_range_end: str
    averages: dict[str, Optional[float]]
    previous_averages: dict[str, Optional[float]]
    is_mock: bool
    metrics: dict[str, List[HealthPoint]]
    heart_rate: List[HeartRatePoint]
    latest_heart_rate: Optional[LatestHeartRate] = None


class EffortRatingInput(BaseModel):
    """Session RPE for one logged activity; muscular load = rpe x minutes."""
    activity_id: str = Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9_-]+$')
    date: date_type
    rpe: int = Field(ge=1, le=10)
    minutes: float = Field(gt=0, le=600)


class MorningCheckinInput(BaseModel):
    date: date_type
    feeling: int = Field(ge=1, le=5)


class ProfileInput(BaseModel):
    """Date of birth; age (and the age-based max HR) is derived for each day."""
    birth_date: date_type


class SeedRange(BaseModel):
    """One personal range as the Fitbit app shows it."""
    low: float = Field(allow_inf_nan=False)
    high: float = Field(allow_inf_nan=False)


class BaselineSeedInput(BaseModel):
    """The Fitbit app's personal ranges, entered once (baseline_seed.py). At least one is required."""
    hrv: Optional[SeedRange] = None
    rhr: Optional[SeedRange] = None
    respiratory_rate: Optional[SeedRange] = None
