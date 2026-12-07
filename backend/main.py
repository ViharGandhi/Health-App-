"""
main.py
=======
FastAPI application — the bridge between the Next.js frontend and the
three algorithm files (strain.py, recovery.py, sleepscore.py).

Routes:
  GET  /api/auth/login         → start Google OAuth
  GET  /api/auth/callback      → receive OAuth code, store session
  GET  /api/auth/status        → is the user connected?
  POST /api/auth/disconnect    → clear session
  GET  /api/dashboard          → all three scores (mock or real)
  GET  /api/recovery           → recovery score detail
  GET  /api/sleep              → sleep score detail
  GET  /api/strain             → strain score detail

Health data is read from Postgres (pg_source.PostgresHealthClient), which the sync worker (backend/sync) keeps
current; requests never call Google.

Run with:
  uvicorn main:app --reload --port 8000
"""

from __future__ import annotations

import sys
import os
import math
import logging
import time
import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict
from datetime import datetime, timedelta, date, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Optional, Literal

# Allow importing the algo files from the project root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import psycopg
from dotenv import load_dotenv

# Load .env file (must be in the backend/ directory)
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

# ── Algorithm imports ──────────────────────────────────────────────────────────
from strain import PERSONAL_HR_MAX_RANGE, StrainConfig, strain_analytics
import user_inputs
from strain_service import calculate_days, strain_response, demo_inputs, load_strain_days
from activity_details import activity_id, activity_summary, build_activity, dashboard_rows, showcase_inputs
from sleepscore import SleepCalculator, SleepData
from sleep_consistency import SleepConsistencyCalculator, SleepNight
from sleep_efficiency import SleepEfficiencyCalculator

# ── App-layer imports ──────────────────────────────────────────────────────────
from auth import router as auth_router, get_session, get_valid_access_token, set_session, COOKIE_NAME
from sync.api import router as sync_router
import pg_source
import pulse_days
import pulse_scoring
import baseline_seed
import health_age
import health_age_weeks
from pg_source import PostgresHealthClient
from health_reader import HealthReader
import user_profile
from sleep_trends import build_consistency_scores, build_sleep_trend, range_start, DateRangeError
from sleep_stress_pipeline import compute_connected_sleep_stress
from sleep_stress import summarize_nights
from mock_sleep_stress import mock_sleep_stress_history
from mock_sleep_stage_ranges import mock_stage_ranges, mock_stage_points
from sleep_heart_rate import select_sleep, build_sleep_heart_rate, mock_sleep_heart_rate_points
from sleep_analytics import sleep_observations, build_sleep_analytics, timing_records, demo_sleep_need_inputs, observation_sri
from sleep_need import SleepNeedResult, format_sleep_minutes
from sleep_need_inputs import SleepNeedInputs, need_components
from sleep_vitals import load_sleep_vitals, sleep_vitals
from recovery_score import recovery_from_history, baseline_bounds, MIN_BASELINE_DAYS, MIN_RECENT_NIGHTS
from recovery_analytics import build_recovery_analytics, demo_recovery_percent, mock_recovery_history, VITALS
from sleep_stage_pipeline import sync_stage_ranges
from health_trends import build_health_response, build_heart_rate_response
from validity import positive, resting_hr, finite_median as median
from provider_payload import InvalidProviderPayload
from strain_analytics import strain_range_start, strain_day, build_strain_analytics
from mock_data import (
    get_mock_dashboard, compute_mock_strain, compute_mock_sleep,
    compute_mock_recovery, get_mock_sleep_consistency_trend, get_mock_sleep_consistency_score,
    get_mock_sleep_efficiency_trend, get_mock_health
)
from models import (
    DashboardResponse, RecoveryResponse, SleepResponse, StrainResponse,
    SleepStages, SleepTrendResponse, SleepConsistencyScoreResponse,
    SleepStressHistoryResponse, HealthResponse, HealthHeartRateResponse,
    EffortRatingInput, MorningCheckinInput, ProfileInput, BaselineSeedInput
)


# ──────────────────────────────────────────────────────────────────────────────
# App setup
# ──────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app):
    from awake_hr_scheduler import scheduler_loop
    from sync import worker as sync_worker
    # The Postgres sync worker (pulse's 15-minute loop). SYNC_WORKER=0 turns it off; it also stays off
    # without DATABASE_URL or Google credentials. A start failure never blocks the app.
    try:
        await asyncio.to_thread(sync_worker.start_worker)
    except Exception as error:  # noqa: BLE001
        logging.getLogger('uvicorn.error').error('Sync worker did not start: %s', type(error).__name__)
    # The 22:00 awake heart-rate job reads what the worker stores, so it runs only beside it.
    task = asyncio.create_task(scheduler_loop()) if sync_worker.current() is not None else None
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        sync_worker.stop_worker()


app = FastAPI(
    title="Ojas Fitness API",
    description="Backend for the Ojas fitness dashboard",
    version="1.0.0",
    lifespan=lifespan,
)

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[FRONTEND_URL, "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=['Server-Timing'],
)

# Mount auth router
app.include_router(auth_router)
app.include_router(sync_router)
from routers import ROUTERS as _phase6_routers  # Phase 6 features (routers/)
for _router in _phase6_routers:
    app.include_router(_router)


@app.middleware("http")
async def data_timings(request: Request, call_next):
    data = request.url.path.startswith('/api/') and not request.url.path.startswith('/api/auth/')
    if data:
        try:
            _client_day(request)
            _client_age(request)
            _client_timezone(request)
            sex = request.headers.get('x-user-sex')
            if sex is not None and sex.lower() not in ('m', 'f'):
                raise HTTPException(400, 'X-User-Sex must be m or f')
        except HTTPException as error:
            return JSONResponse({'detail': error.detail}, status_code=error.status_code)
    started = time.perf_counter()
    response = await call_next(request)
    if data:
        response.headers['Server-Timing'] = f'api;dur={(time.perf_counter() - started) * 1000:.1f}'
    return response


@app.exception_handler(InvalidProviderPayload)
async def provider_payload_error(request: Request, error: InvalidProviderPayload):
    return JSONResponse({'detail': 'Google Health returned malformed data; retry or refresh',
                         'reason': 'invalid_provider_payload'}, status_code=502)


@app.exception_handler(psycopg.Error)
async def database_error(request: Request, error: psycopg.Error):
    # Only the error type is logged: a database message can quote row values.
    logging.getLogger('uvicorn.error').error('Health database unavailable: %s', type(error).__name__)
    return JSONResponse({'detail': 'The health database is unavailable. Please retry.'}, status_code=503)


@app.exception_handler(DateRangeError)
@app.exception_handler(OverflowError)
async def unrepresentable_range(request: Request, error):
    return JSONResponse({'detail': 'Requested date or range cannot be represented',
                         'reason': 'unrepresentable_range'}, status_code=400)


USER_AGE = int(os.getenv("USER_AGE", "22"))



# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

async def _get_token(request: Request, response: Response) -> Optional[str]:
    """Returns a valid access token from the session, or None if not connected."""
    if hasattr(request.state, 'valid_health_token'):
        return request.state.valid_health_token
    session = get_session(request)
    if not session:
        if COOKIE_NAME in request.cookies:
            raise HTTPException(401, 'Invalid Google Health session; reconnect')
        return None
    old_token = session.get("access_token")
    token = await get_valid_access_token(session)
    if not token:
        raise HTTPException(401, 'Google Health session expired; reconnect')
    if token and token != old_token:
        set_session(response, session)
    if token:
        request.state.valid_health_token = token
    return token


def _client_day(request: Request) -> date:
    """Use the wearer's device calendar day for Google daily summaries."""
    supplied = request.headers.get("x-user-date")
    if supplied is not None:
        try:
            return date.fromisoformat(supplied)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid X-User-Date")
    return datetime.now(_client_timezone(request)).date()


def _real_today(tz) -> date:
    """The current date in `tz` (X-User-Date is the day being viewed, not necessarily today)."""
    return datetime.now(tz).date()


def _client_timezone(request: Request):
    try:
        return ZoneInfo(request.headers.get('x-user-timezone', 'UTC'))
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(400, 'Invalid X-User-Timezone')


def _client_age(request: Request) -> Optional[int]:
    supplied = request.headers.get("x-user-age")
    age = None
    if supplied is not None:
        try:
            age = int(supplied)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid X-User-Age")
        if not 18 <= age <= 100:
            raise HTTPException(status_code=400, detail="Age must be between 18 and 100")
    profile = _stored_profile(request)
    if profile and profile.get('age') is not None and (profile.get('birth_date') or age is None):
        age = profile['age']
        if not 18 <= age <= 100:
            return None  # Existing score models support adults only.
    return age


def _client_max_hr(request: Request) -> Optional[float]:
    """The user's own maximum heart rate, replacing the age estimate in Strain."""
    supplied = request.headers.get("x-user-max-hr")
    if supplied is None:
        return None
    low, high = PERSONAL_HR_MAX_RANGE
    try:
        value = float(supplied)
    except ValueError:
        value = None
    if value is None or not low <= value <= high:  # NaN fails this comparison too.
        raise HTTPException(status_code=400, detail=f"Max heart rate must be between {low} and {high}")
    return value


def _stored_profile(request: Request):
    """The signed-in user's saved profile version for the request's day, or None."""
    if hasattr(request.state, 'health_profile'):
        return request.state.health_profile
    user = _postgres_user(request)
    profile = None
    if user is not None:
        try:
            with pg_source.connection() as conn:
                profile = user_profile.profile(conn, user, _client_day(request))
        except (psycopg.Error, OSError) as error:
            raise _database_unavailable(error) from error
    request.state.health_profile = profile
    return profile


# ──────────────────────────────────────────────────────────────────────────────
# Real-data computation (called when Google token is available)
# ──────────────────────────────────────────────────────────────────────────────

STRAIN_CONFIG = StrainConfig.from_env(os.environ)


class RequestProfile:
    """The request's Strain profile, without health data: what demo mode scores with."""
    strain_timezone = timezone.utc
    strain_sex = 'm'
    strain_sex_defaulted = True
    strain_hr_max = None


def _health_client(token: str, request: Request):
    """The connected user's PostgresHealthClient with the request's Strain profile (time zone, sex, max HR).
    For token 'demo' a RequestProfile carrying only that profile."""
    session = get_session(request) or {}
    identity = session.get("health_user_id")
    if token != 'demo' and session and (not isinstance(identity, str) or not identity.strip()):
        raise HTTPException(401, 'Google Health account identity missing; reconnect to restore your saved account')
    if token == 'demo':
        client = RequestProfile()
    else:
        user = _postgres_user(request)
        if user is None:
            raise HTTPException(401, 'Reconnect Google Health to restore your saved account')
        client = PostgresHealthClient(user)
    client.strain_timezone = _client_timezone(request)
    sex = request.headers.get("x-user-sex") or os.getenv("USER_SEX")
    profile = _stored_profile(request)
    if profile and profile.get('sex') in ('male', 'female'):
        sex = {'male': 'm', 'female': 'f'}[profile['sex']]
    if sex is not None and sex.lower() not in ("m", "f"):
        raise HTTPException(400, "X-User-Sex must be m or f")
    client.strain_sex, client.strain_sex_defaulted = (sex or "m").lower(), sex is None
    client.strain_hr_max = _client_max_hr(request)
    return client


def _database_unavailable(error: BaseException) -> HTTPException:
    logging.getLogger('uvicorn.error').error('Health database unavailable: %s', type(error).__name__)
    return HTTPException(503, 'The health database is unavailable. Please retry.')


def _postgres_user(request: Request) -> Optional[int]:
    """The Postgres user of the signed-in Google Health identity, if its grant is live; else None."""
    if hasattr(request.state, 'postgres_user'):
        return request.state.postgres_user
    identity = (get_session(request) or {}).get('health_user_id')
    user = None
    if isinstance(identity, str) and identity.strip():
        if not pg_source.database_configured():
            raise HTTPException(503, 'The health database is not configured.')
        try:
            user = pg_source.grant_user_id(identity)
        except (psycopg.Error, OSError) as error:
            raise _database_unavailable(error) from error
    request.state.postgres_user = user
    return user


def _is_postgres(client) -> bool:
    return getattr(client, 'backend', None) == 'postgres'


def _demo_dashboard(request: Request, day: date | None = None):
    client = _health_client('demo', request)
    return get_mock_dashboard(day or _client_day(request), _client_age(request),
                              client.strain_timezone, client.strain_sex, STRAIN_CONFIG)


async def _input_owner(request: Request, response: Response) -> int:
    """The Postgres user saving what the user enters; connected accounts only."""
    token = await _get_token(request, response)
    if not token:
        raise HTTPException(401, 'Connect Google Health to save ratings and check-ins')
    return _health_client(token, request).user_id


def _input_range(request: Request, start: Optional[date], end: Optional[date]) -> tuple[date, date]:
    end = end or _client_day(request)
    start = start or end - timedelta(days=27)
    if start > end or (end - start).days > 400:
        raise HTTPException(400, 'Choose a range of at most 400 days')
    return start, end


def _not_future(request: Request, day: date) -> None:
    if day > _client_day(request):
        raise HTTPException(400, 'Cannot save an entry for a future day')


@app.get('/api/effort')
async def effort_list(request: Request, response: Response, start: Optional[date] = None, end: Optional[date] = None):
    user = await _input_owner(request, response)
    return await pg_source.run(user_inputs.efforts, user, *_input_range(request, start, end))


@app.put('/api/effort')
async def effort_save(body: EffortRatingInput, request: Request, response: Response):
    user = await _input_owner(request, response)
    _not_future(request, body.date)
    return await pg_source.run(user_inputs.save_effort, user, body.activity_id, body.date, body.rpe, body.minutes)


@app.delete('/api/effort/{activity_id}')
async def effort_delete(activity_id: str, request: Request, response: Response):
    user = await _input_owner(request, response)
    await pg_source.run(user_inputs.delete_effort, user, activity_id)
    return {'deleted': True}


@app.get('/api/checkins')
async def checkin_list(request: Request, response: Response, start: Optional[date] = None, end: Optional[date] = None):
    user = await _input_owner(request, response)
    return {'checkins': await pg_source.run(user_inputs.checkins, user, *_input_range(request, start, end))}


@app.put('/api/checkins')
async def checkin_save(body: MorningCheckinInput, request: Request, response: Response):
    user = await _input_owner(request, response)
    _not_future(request, body.date)
    return await pg_source.run(user_inputs.save_checkin, user, body.date, body.feeling)


@app.get('/api/profile')
async def profile_endpoint(request: Request, response: Response):
    token = await _get_token(request, response)
    if not token:
        raise HTTPException(401, 'Connect Google Health to view your profile')
    client = _health_client(token, request)
    profile = await pg_source.run(user_profile.profile, client.user_id, _client_day(request))
    return {'user_id': client.user_id, 'birth_date': profile.get('birth_date') if profile else None,
            'age': profile.get('age') if profile else None, 'sex': profile.get('sex') if profile else 'unknown',
            'timezone': profile.get('timezone') if profile else str(client.strain_timezone),
            'profile_version_id': profile.get('profile_version_id') if profile else None}


@app.put('/api/profile')
async def profile_save(body: ProfileInput, request: Request, response: Response):
    """Remember the date of birth so age, and the age-based max HR, stay current every day."""
    user = await _input_owner(request, response)
    if not 18 <= user_profile.age_on(body.birth_date, _client_day(request)) <= 100:
        raise HTTPException(400, 'Age must be between 18 and 100')
    current = await pg_source.run(user_profile.profile, user, _client_day(request))
    if (current or {}).get('birth_date') != body.birth_date.isoformat():
        try:
            # Effective from the birth date itself, so every scored day uses the age it had then.
            await pg_source.run(lambda conn, *args: user_profile.save_profile(
                conn, *args, birth_date=body.birth_date, sex=(current or {}).get('sex', 'unknown'),
                timezone_name=str(_client_timezone(request))), user, body.birth_date)
        except ValueError as error:
            raise HTTPException(400, str(error))
    request.state.__dict__.pop('health_profile', None)
    return await profile_endpoint(request, response)


@app.get('/api/baseline-seed')
async def baseline_seed_endpoint(request: Request, response: Response):
    """The one-time Fitbit baseline seed: the saved ranges (read-only), their conversion and today's weight."""
    user = await _input_owner(request, response)
    return await pg_source.run(baseline_seed.describe, user, _client_day(request))


@app.put('/api/baseline-seed')
async def baseline_seed_save(body: BaselineSeedInput, request: Request, response: Response):
    """Saves the seed once; afterwards it is locked (409) and only the user's own nights move the baseline."""
    user = await _input_owner(request, response)
    ranges = {metric: (pair['low'], pair['high']) for metric, pair in body.model_dump(exclude_none=True).items()}
    try:
        await pg_source.run(baseline_seed.save, user, ranges)
    except baseline_seed.SeedLocked:
        raise HTTPException(409, 'Your Fitbit baselines are already saved and cannot be changed')
    except ValueError as error:
        raise HTTPException(400, str(error))
    return await pg_source.run(baseline_seed.describe, user, _client_day(request))


@app.get('/api/health-age')
async def health_age_endpoint(request: Request, response: Response, demo: bool = False, week: Optional[date] = None):
    """Weekly Health Age (Google's Coachable Health Age, health_age.py): the latest Sunday's snapshot, 26 weeks of
    history and the next update. `week`: one of those Sundays instead (the screen's week switcher); others fall back
    to the latest. Demo: synthetic inputs through the same calculation, nothing read or stored."""
    token = None if demo else await _get_token(request, response)
    response.headers['Cache-Control'] = 'no-store'
    if not token:
        supplied = request.headers.get('x-user-age')
        age = int(supplied) if supplied and supplied.isdigit() and 18 <= int(supplied) <= 100 else None
        return health_age.demo_response(datetime.now(_client_timezone(request)).date(), age, week)
    user = _health_client(token, request).user_id
    return await pg_source.run(health_age_weeks.response, user, health_age_weeks.now(), week)


async def _compute_real_strain(client: HealthReader, target_date: date, age: Optional[int] = None,
                               *, samples=None, sessions=None) -> StrainResponse:
    start = target_date - timedelta(days=27)
    if samples is None:
        values, _ = await load_strain_days(client, start, target_date, datetime.now(timezone.utc), age, STRAIN_CONFIG)
    else:
        values = calculate_days(start, target_date, datetime.now(timezone.utc), getattr(client, "strain_timezone", timezone.utc),
                            age, getattr(client, "strain_sex", "m"), getattr(client, "strain_sex_defaulted", True),
                            (samples, sessions or [], [], {}), STRAIN_CONFIG, hr_max=getattr(client, "strain_hr_max", None))
    return strain_response(values[target_date], values, "connected", age, config=STRAIN_CONFIG)


async def _load_sleep_need_inputs(client: HealthReader, today: date, age: Optional[int] = None, *, include_today: bool = True) -> SleepNeedInputs:
    first = today - timedelta(days=8)
    end = today if include_today else today - timedelta(days=1)
    sleep, naps, calculated = await asyncio.gather(client.get_sleep_need_history(today - timedelta(days=7), end),
        client.get_nap_minutes_history(today - timedelta(days=1), end),
        load_strain_days(client, first, end, datetime.now(timezone.utc), age, STRAIN_CONFIG))
    values, _ = calculated
    # Sleep's existing percent adapter converts this directly back to 0–21.
    # No personal-capacity normalization; its logistic formula/caps are unchanged.
    strain = {day: value["strain"] / 21 * 100 if value["strain"] is not None and value["coverage"] > 0 else None
              for day, value in values.items()}
    return SleepNeedInputs(sleep, strain, naps)


async def _compute_real_sleep(client: HealthReader, target_date: date, need: SleepNeedResult | None, age: Optional[int] = None) -> SleepResponse:
    raw = await client.get_sleep_session(target_date)
    if not raw or not raw['sleep_duration_available']:
        # Missing, pending or impossible summary durations cannot establish a score.
        return SleepResponse(
            score=None, sleep_need_hours=need.total_need_min / 60 if need else None, total_sleep_hours=0.0,
            sleep_need=asdict(need) if need else None,
            sleep_debt_hours=need.sleep_debt_min / 60 if need else None, efficiency_pct=None,
            stages=SleepStages(deep_minutes=0, rem_minutes=0, core_minutes=0, awake_minutes=0, total_minutes=0),
            duration_score=0.0, stage_score=0.0, restfulness_score=0.0, hr_dip_score=0.0,
            is_mock=False,
            components_available={name: False for name in ('duration', 'stages', 'efficiency', 'sleeping_hrv', 'sleeping_hr', 'hr_dip', 'restfulness')},
            partial=True, status_reason='sleep_duration_unavailable',
        )

    sleep = SleepData(
        total_duration=raw["total_duration"],
        deep_sleep_duration=raw["deep_sleep_duration"],
        rem_sleep_duration=raw["rem_sleep_duration"],
        core_sleep_duration=raw["core_sleep_duration"],
        awake_duration=raw["awake_duration"],
        in_bed_duration=raw["in_bed_duration"],
        sleep_start_time=raw.get("sleep_start_time"),
        sleep_end_time=raw.get("sleep_end_time"),
        interruption_count=raw.get("interruption_count", 0),
        nap_duration_seconds=raw.get("nap_duration_seconds", 0.0),
        sleep_latency_seconds=raw.get("sleep_latency_seconds"),
    )

    sleep_need = need.total_need_min / 60 if need else None
    vitals = await load_sleep_vitals(client, target_date, age)
    sleeping_hrv = vitals['hrv']
    sleeping_hr = vitals['rhr']
    from awake_heart_rate import previous_awake_hr
    awake_baseline = await previous_awake_hr(client, target_date)
    waking_hr = awake_baseline.get('value') if awake_baseline else None

    score = SleepCalculator.calculate_score(
        sleep=sleep,
        sleep_need=sleep_need,
        sleeping_hrv=sleeping_hrv,
        sleeping_hr=sleeping_hr,
        waking_hr=waking_hr,
        hrv_baseline=vitals['hrv_baseline'],
        sleeping_hr_baseline=vitals['rhr_baseline'],
        allow_waking_hr_fallback=False,
        age=age if age is not None else USER_AGE,
    ) if sleep_need is not None else None

    total_h = sleep.total_duration / 3600.0
    dur_score = SleepCalculator.compute_duration_score(
        total_h, sleep_need) if sleep_need is not None else None

    efficiency = SleepEfficiencyCalculator.calculate_single_night(sleep.total_duration, sleep.in_bed_duration)
    stages = SleepStages(
        deep_minutes=round(sleep.deep_sleep_duration / 60, 1),
        rem_minutes=round(sleep.rem_sleep_duration / 60, 1),
        core_minutes=round(sleep.core_sleep_duration / 60, 1),
        awake_minutes=round(sleep.awake_duration / 60, 1),
        total_minutes=round(sleep.total_duration / 60, 1),
    )
    sleep_debt = need.sleep_debt_min / 60 if need else None
    restfulness = SleepCalculator.compute_restfulness_score(sleep)
    hr_dip = SleepCalculator.compute_hr_dip_score(sleeping_hr, waking_hr)
    sn_s = sleep_need * 3600 if sleep_need is not None else 0
    deep_tgt = SleepCalculator.optimal_deep_ratio(age if age is not None else USER_AGE)
    d_s = min(100.0, (sleep.deep_sleep_duration / sn_s / deep_tgt) * 100) if sn_s > 0 else 0
    r_s = min(100.0, (sleep.rem_sleep_duration  / sn_s / 0.20) * 100) if sn_s > 0 else 0
    c_s = min(100.0, (sleep.core_sleep_duration / sn_s / 0.50) * 100) if sn_s > 0 else 0
    stage_score = 0.40 * d_s + 0.40 * r_s + 0.20 * c_s if need else None
    # Seven consecutive nights are required for timing variability.
    history_nights = await client.get_sleep_history_nights(days=7, end_date=target_date)
    parsed_nights = [
        SleepNight(night_date=n["date"], bed_time=n["bed_time"], wake_time=n["wake_time"])
        for n in history_nights
    ]
    consistency_res = SleepConsistencyCalculator.calculate(parsed_nights)
    deep_sleep_hrv = await client.get_deep_sleep_hrv(target_date)
    available = {
        'duration': need is not None, 'stages': need is not None and raw.get('stage_breakdown_available', False),
        'efficiency': efficiency is not None,
        'sleeping_hrv': positive(sleeping_hrv) and positive(vitals['hrv_baseline']),
        'sleeping_hr': resting_hr(sleeping_hr) is not None and resting_hr(vitals['rhr_baseline']) is not None,
        'hr_dip': resting_hr(sleeping_hr) is not None and resting_hr(waking_hr) is not None,
        'restfulness': raw.get('restfulness_available', False),
    }
    defaults = {'duration': 0., 'stages': 0., 'efficiency': 50., 'sleeping_hrv': 50.,
                'sleeping_hr': 50., 'hr_dip': 50., 'restfulness': restfulness}
    weights = {'duration': .27, 'stages': .20, 'efficiency': .10, 'sleeping_hrv': .05,
               'sleeping_hr': .05, 'hr_dip': .18, 'restfulness': .15}

    return SleepResponse(
        components_available=available,
        defaulted_components={key: defaults[key] for key, valid in available.items() if not valid},
        component_coverage=sum(weights[key] for key, valid in available.items() if valid),
        partial=not all(available.values()), status_reason='sleep_need_unavailable' if need is None else None,
        score=round(score, 1) if score is not None else None,
        sleep_need_hours=sleep_need,
        sleep_need=asdict(need) if need else None,
        total_sleep_hours=round(total_h, 2),
        sleep_debt_hours=sleep_debt,
        efficiency_pct=efficiency,
        stages=stages,
        sleeping_hrv=sleeping_hrv,
        hrv_baseline=vitals['hrv_baseline'], rhr_baseline=vitals['rhr_baseline'],
        hrv_baseline_nights=vitals['hrv_baseline_nights'], rhr_baseline_nights=vitals['rhr_baseline_nights'],
        baseline_window_days=vitals['baseline_window_days'],
        baseline_start=vitals['baseline_start'], baseline_end=vitals['baseline_end'],
        deep_sleep_hrv=deep_sleep_hrv,
        sleeping_hr=sleeping_hr,
        consistency_minutes=consistency_res.timing_variability_minutes,
        waking_hr=waking_hr,
        waking_hr_date=(target_date - timedelta(days=1)).isoformat(),
        waking_hr_sample_count=awake_baseline.get('sample_count', 0) if awake_baseline else 0,
        hr_dip_pct=(waking_hr - sleeping_hr) / waking_hr * 100 if waking_hr and sleeping_hr else None,
        average_bed_time=consistency_res.average_bed_time_str,
        average_wake_time=consistency_res.average_wake_time_str,
        sleep_start=raw.get("sleep_start_time") and raw["sleep_start_time"].strftime("%I:%M %p"),
        sleep_end=raw.get("sleep_end_time") and raw["sleep_end_time"].strftime("%I:%M %p"),
        duration_score=round(dur_score, 1) if dur_score is not None else None,
        stage_score=round(stage_score, 1) if stage_score is not None else None,
        restfulness_score=round(restfulness, 1),
        hr_dip_score=round(hr_dip, 1),
        is_mock=False,
    )


async def _compute_real_recovery(
    client: HealthReader,
    target_date: date,
    sleep_hours: Optional[float] = None,
    sleep_efficiency_pct: Optional[float] = None,
    *, history: Optional[dict] = None, age: Optional[int] = None,
) -> RecoveryResponse:
    if history is None:
        history = await client.get_health_history(target_date - timedelta(days=14), target_date, ("hrv", "rhr"))
    comparison_start = (target_date - timedelta(days=14)).isoformat()
    today_key = target_date.isoformat()
    today_hrv_point = next((point for point in history["hrv"] if point["date"] == today_key), None)
    today_rhr_point = next((point for point in history["rhr"] if point["date"] == today_key), None)
    today_hrv = today_hrv_point["value"] if today_hrv_point else None
    today_rhr = today_rhr_point["value"] if today_rhr_point else None
    rhr_method = today_rhr_point.get("method") if today_rhr_point else None
    hrv_history = [point["value"] for point in history["hrv"] if comparison_start <= point["date"] < today_key and positive(point.get('value'))]
    rhr_history = [point["value"] for point in history["rhr"] if comparison_start <= point["date"] < today_key and resting_hr(point.get('value'), age) is not None and point.get("method") == rhr_method]
    calibrating = (
        not positive(today_hrv) or resting_hr(today_rhr, age) is None
        or len(hrv_history) < 7 or len(rhr_history) < 7
    )
    return RecoveryResponse(
        estimator='descriptive_vitals',
        score=None, status="calibrating" if calibrating else "signals",
        today_hrv=today_hrv if positive(today_hrv) else None,
        today_rhr=resting_hr(today_rhr, age),
        hrv_baseline=round(median(hrv_history), 1) if len(hrv_history) >= 7 else None,
        rhr_baseline=round(median(rhr_history), 1) if len(rhr_history) >= 7 else None,
        hrv_reference_count=len(hrv_history), rhr_reference_count=len(rhr_history),
        rhr_method=rhr_method,
        sleep_hours=sleep_hours, sleep_efficiency_pct=sleep_efficiency_pct,
        training_recommendation="",
        is_calibrating=calibrating,
        is_mock=False,
    )


async def _sleep_screen_need(client, day: date, age: Optional[int]) -> tuple[SleepNeedResult, SleepNeedResult]:
    """The Sleep screen's need and debt: pulse's (pulse_days.sleep_debt), for the night ending on `day` and for
    tonight. Recovery keeps its own need (_recovery_sleep_need)."""
    debt = await pulse_days.sleep_debt(client, day, age)
    return pulse_days.need_result(debt), pulse_days.need_result(debt, tonight=True)


async def _recovery_sleep_need(client: HealthReader, today: date, age: Optional[int]) -> SleepNeedResult | None:
    """Share Sleep's fetched history, using only inputs before last night's sleep."""
    inputs = await _load_sleep_need_inputs(client, today, age, include_today=False)
    return inputs.for_tonight(today - timedelta(days=1))


async def _compute_connected_recovery(client: HealthReader, today: date,
                                      age: Optional[int] = None) -> RecoveryResponse:
    start, _ = baseline_bounds(today)
    history, sleep, need = await asyncio.gather(
        client.get_health_history(start, today, ("hrv", "rhr", "respiratory_rate", "skin_temperature")),
        client.get_sleep_session(today),
        _recovery_sleep_need(client, today, age),
    )
    windows = await client.night_hrv_windows(today) if _is_postgres(client) else None
    return await _recovery_response(client, today, history, sleep, need, age, windows,
                                    seed=await _baseline_seed(client))


async def _baseline_seed(client):
    """The connected user's one-time Fitbit baseline seed (baseline_seed.py), or None."""
    if not _is_postgres(client):
        return None
    return await pg_source.run(baseline_seed.load, client.user_id)


async def _recovery_response(client, today: date, history: dict, sleep: dict | None,
                             need: SleepNeedResult | None, age: Optional[int] = None,
                             hrv_windows: Optional[int] = None, *, seed=None) -> RecoveryResponse:
    sleep_min = (sleep["total_duration"] / 60
                 if sleep and sleep.get("sleep_duration_available") else None)
    estimate = recovery_from_history(history, today, sleep_min, need.total_need_min if need else None, age, hrv_windows,
                                     seed=seed)
    sleep_hours = round(sleep_min / 60, 2) if sleep_min is not None else None
    efficiency = (SleepEfficiencyCalculator.calculate_single_night(sleep["total_duration"], sleep["in_bed_duration"])
                  if sleep_min is not None else None)
    # Retain the existing 14-day descriptive comparisons, separate from the
    # excluded-recent 60-day scoring reference; reuse the same fetched records.
    response = await _compute_real_recovery(client, today, sleep_hours, efficiency, history=history, age=age)
    reason = (f"Building reference: {estimate.baseline_days}/{MIN_BASELINE_DAYS} baseline HRV days; "
              f"{estimate.recent_nights}/{MIN_RECENT_NIGHTS} recent nights required."
              if estimate.status == "building_reference" else
              "Estimated baseline-relative recovery; above normal means higher than usual, not necessarily better.")
    if estimate.rejected_readings.get('hrv_today_low_coverage'):
        reason += " Last night's HRV came from under 3 hours of readings, so your past week's HRV was used instead."
    if estimate.confidence == "low":
        reason += " Low confidence: under four weeks of reference, so treat the percentage as a rough guide."
    seeded = len(seed.pseudo_days("hrv", today)) if seed is not None and "hrv" in seed.ranges else 0
    if seeded and estimate.status == "ok":
        reason += (f" Your reference also counts {seeded} nights from the ranges you entered from the Fitbit app,"
                   " until your own nights fill it.")
    return response.model_copy(update={**asdict(estimate), "score": estimate.percent,
                                       'estimator': 'connected_recovery',
                                       "status_reason": reason,
                                       "training_recommendation": reason,
                                       "is_calibrating": estimate.status == "building_reference"})


async def _demo_recovery_analytics(end: date, timeframe: str, demo: str, request: Request | None = None) -> dict:
    previous_start = range_start(range_start(end, timeframe) - timedelta(days=1), timeframe)
    start, _ = baseline_bounds(previous_start)
    history = mock_recovery_history(start, end)
    sleep_start = min(previous_start, end - timedelta(days=30)) - timedelta(days=8)
    sleeps = sleep_observations(mock_stage_points(end, (end - sleep_start).days + 1), end, is_mock=True)
    night = next((s for s in sleeps if s["date"] == end.isoformat()), None)
    raw = ({"total_duration": (night["asleep_minutes"] or 0) * 60,
            "in_bed_duration": night["period_minutes"] * 60,
            "sleep_duration_available": night["asleep_minutes"] is not None} if night else None)
    need = demo_sleep_need_inputs(sleeps, end).for_tonight(end - timedelta(days=1))
    current = ((_demo_dashboard(request, end) if request else get_mock_dashboard(end)).recovery if demo == "legacy"
               else (await _recovery_response(None, end, history, raw, need, _client_age(request) if request else None)).model_copy(update={"is_mock": True}))
    return build_recovery_analytics(history, sleeps, end, timeframe, current.model_dump(), is_mock=True, demo_mode=demo, age=_client_age(request) if request else None)


# ──────────────────────────────────────────────────────────────────────────────
# API Routes
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    return {"status": "ok", "message": "Ojas Fitness API is running"}


@app.get("/api/dashboard", response_model=DashboardResponse)
async def dashboard(request: Request, response: Response):
    """
    Returns all three scores in one call.
    Mock mode if no Google token is present; real mode otherwise.
    """
    token = await _get_token(request, response)
    if not token:
        if get_session(request):
            raise HTTPException(401, "Reconnect Google Health to refresh dashboard data")
        return _demo_dashboard(request)

    client = _health_client(token, request)
    today = _client_day(request)
    age = _client_age(request)

    # Sleep uses pulse's need and debt; Recovery computes its own sleep need.
    need, tonight = await _sleep_screen_need(client, today, age)
    sleep   = await _compute_real_sleep(client, today, need, age)
    sleep.tonight_sleep_need = asdict(tonight)
    strain  = await _compute_real_strain(client, today, age)
    recovery = await _compute_connected_recovery(client, today, age)

    return DashboardResponse(
        recovery=recovery,
        sleep=sleep,
        strain=strain,
        date=today.strftime("%Y-%m-%d"),
        is_mock=False,
    )


@app.get("/api/recovery", response_model=RecoveryResponse)
async def recovery_endpoint(request: Request, response: Response, demo: Literal["legacy", "estimate"] = "legacy"):
    token = await _get_token(request, response)
    if not token:
        if get_session(request):
            raise HTTPException(401, "Reconnect Google Health to refresh recovery data")
        if demo == "estimate":
            return (await _demo_recovery_analytics(_client_day(request), "W", demo, request))["current"]
        mock = _demo_dashboard(request)
        return mock.recovery

    client = _health_client(token, request)
    today = _client_day(request)
    return await _compute_connected_recovery(client, today, _client_age(request))


@app.get("/api/recovery/analytics")
async def recovery_analytics_endpoint(request: Request, response: Response,
                                      timeframe: Literal["W", "M", "6M"] = "W",
                                      end_date: date | None = None,
                                      demo: Literal["legacy", "estimate"] = "estimate", sample: bool = False):
    today = _client_day(request)
    end = end_date or today
    if end > today:
        raise HTTPException(400, "Recovery history cannot end in the future")
    if sample:
        return await _demo_recovery_analytics(end, timeframe, demo, request)
    token = await _get_token(request, response)
    if not token:
        if get_session(request):
            raise HTTPException(401, "Reconnect Google Health to refresh recovery data")
        return await _demo_recovery_analytics(end, timeframe, demo, request)
    previous_start = range_start(range_start(end, timeframe) - timedelta(days=1), timeframe)
    start, _ = baseline_bounds(previous_start)
    client = _health_client(token, request)
    age = _client_age(request)
    sleep_start = min(previous_start, end - timedelta(days=30))
    history, records, need, (sleep_need, _) = await asyncio.gather(
        client.get_health_history(start, end, VITALS),
        client._sleep_records(sleep_start, end),
        _recovery_sleep_need(client, end, age),
        _sleep_screen_need(client, end, age),
    )
    night = next((record for record in records if record["date"] == end), None)
    seed = await _baseline_seed(client)
    current = await _recovery_response(client, end, history, night, need, age, seed=seed)
    sleeps = []
    for record in records:
        performance = None
        # The night's sleep performance (the Home Sleep ring) uses the Sleep screen's (pulse's) need.
        if record is night and record["sleep_duration_available"]:
            data = SleepData(record["total_duration"], record["deep_sleep_duration"], record["rem_sleep_duration"],
                             record["core_sleep_duration"], record["awake_duration"], record["in_bed_duration"],
                             record["sleep_start_time"], record["sleep_end_time"], record["interruption_count"],
                             sleep_latency_seconds=record.get("sleep_latency_seconds"))
            vitals = sleep_vitals(history, end, age)
            from awake_heart_rate import previous_awake_hr
            awake_baseline = await previous_awake_hr(client, end)
            performance = round(SleepCalculator.calculate_score(data, sleep_need.total_need_min / 60,
                           sleeping_hrv=vitals['hrv'], sleeping_hr=vitals['rhr'],
                           waking_hr=awake_baseline.get('value') if awake_baseline else None,
                           hrv_baseline=vitals['hrv_baseline'], sleeping_hr_baseline=vitals['rhr_baseline'],
                           allow_waking_hr_fallback=False,
                           age=age if age is not None else USER_AGE), 1)
        sleeps.append({"date": record["date"].isoformat(), "performance": performance,
                       "asleep_minutes": record["total_duration"] / 60 if record["sleep_duration_available"] else None,
                       "bed_time": record["sleep_start_time"].isoformat(), "wake_time": record["sleep_end_time"].isoformat()})
    return build_recovery_analytics(history, sleeps, end, timeframe, current.model_dump(), is_mock=False, age=age,
                                    seed=seed)


@app.get("/api/sleep", response_model=SleepResponse)
async def sleep_endpoint(request: Request, response: Response):
    token = await _get_token(request, response)
    if not token:
        mock = _demo_dashboard(request)
        return mock.sleep

    client = _health_client(token, request)
    today = _client_day(request)
    age = _client_age(request)
    need, tonight = await _sleep_screen_need(client, today, age)
    sleep = await _compute_real_sleep(client, today, need, age)
    sleep.tonight_sleep_need = asdict(tonight)
    return sleep


@app.get('/api/health/awake-heart-rate')
async def awake_heart_rate_endpoint(request: Request, response: Response, day: date | None = None):
    from awake_heart_rate import read_baseline
    token = await _get_token(request, response)
    if not token:
        raise HTTPException(401, 'Connect Google Health to view awake heart rate')
    client = _health_client(token, request)
    day = day or _client_day(request) - timedelta(days=1)
    saved = await pg_source.run(read_baseline, client.user_id, day, client.strain_timezone)
    return saved or {'date': str(day), 'status': 'not_calculated', 'value': None}


@app.post('/api/sleep/awake-heart-rate/recalculate')
async def recalculate_awake_heart_rate(request: Request, response: Response, sleep_date: date | None = None):
    from awake_heart_rate import collect_awake_hr
    token = await _get_token(request, response)
    if not token:
        raise HTTPException(401, 'Connect Google Health to recalculate awake heart rate')
    client = _health_client(token, request)
    target = sleep_date or _client_day(request)
    if target > datetime.now(client.strain_timezone).date():
        raise HTTPException(400, 'Future sleep dates cannot be recalculated')
    try:
        baseline = await collect_awake_hr(client, target - timedelta(days=1), force=True)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    age = _client_age(request)
    need, _ = await _sleep_screen_need(client, target, age)
    sleep = await _compute_real_sleep(client, target, need, age)
    return {'awake_heart_rate': baseline, 'sleep': sleep.model_dump()}


@app.get("/api/sleep/need")
async def sleep_need_endpoint(request: Request, response: Response):
    today = _client_day(request)
    token = await _get_token(request, response)
    if not token and get_session(request):
        raise HTTPException(401, "Reconnect Google Health to refresh sleep data")
    if token:
        inputs = await _load_sleep_need_inputs(_health_client(token, request), today, _client_age(request))
    else:
        nights = sleep_observations(mock_stage_points(today, 9), today, is_mock=True)
        inputs = demo_sleep_need_inputs(nights, today, _demo_dashboard(request).strain.score_100)
    tonight = inputs.for_tonight(today)
    last_night = inputs.for_tonight(today - timedelta(days=1))
    return {"date": today.isoformat(), "is_mock": not token, 'estimator': 'bounded_sleep_need',
            "status": "estimated" if tonight else "missing_strain",
            **(asdict(tonight) if tonight else {}),
            "formatted_total_need": format_sleep_minutes(tonight.total_need_min) if tonight else None,
            "last_night": asdict(last_night) if last_night else None}


@app.get("/api/sleep/analytics")
async def sleep_analytics_endpoint(request: Request, response: Response, timeframe: Literal["W", "M", "6M"] = "W", demo: bool = False):
    today = _client_day(request)
    start = range_start(today, timeframe)
    history_start = min(range_start(start - timedelta(days=1), timeframe) - timedelta(days=8), today - timedelta(days=34))
    session = get_session(request)
    token = None if demo else await _get_token(request, response)
    if not token and session and not demo:
        raise HTTPException(401, "Reconnect Google Health to refresh sleep data")
    if not token:
        points = mock_stage_points(today, (today - history_start).days + 1)
    else:
        client = _health_client(token, request)
        points = await client.get_sleep_stage_points(history_start, today)
    nights = sleep_observations(points, today, is_mock=not token)
    if token:
        need, tonight = await _sleep_screen_need(client, today, _client_age(request))
        sri = await pulse_days.sri_by_day(client, client.strain_timezone, history_start, today)
        consistency = {day.isoformat(): value for day, value in sri.items()}
    else:
        inputs = demo_sleep_need_inputs(nights, today, _demo_dashboard(request).strain.score_100)
        need, tonight = inputs.for_tonight(today - timedelta(days=1)), inputs.for_tonight(today)
        consistency = None
    if token and need and nights and nights[-1]["date"] == today.isoformat() and nights[-1]["status"] == "ok":
        current = await _compute_real_sleep(client, today, need, _client_age(request))
        # Only attach the current algorithm result when its period matches this identified sleep.
        if (current.sleep_start == datetime.fromisoformat(nights[-1]["bed_time"]).strftime("%I:%M %p")
                and current.sleep_end == datetime.fromisoformat(nights[-1]["wake_time"]).strftime("%I:%M %p")
                and abs(current.stages.total_minutes - nights[-1]["asleep_minutes"]) < 1):
            nights[-1].update(performance=current.score, need_minutes=need.total_need_min,
                             need_components=need_components(need), sleep_debt_minutes=need.sleep_debt_min,
                             components_available=current.components_available,
                             defaulted_components=current.defaulted_components,
                             component_coverage=current.component_coverage, partial=current.partial)
    result = build_sleep_analytics(nights, today, timeframe, not token, sri=consistency)
    result["tonight_sleep_need"] = asdict(tonight) if tonight else None
    return result


async def _activity_inputs(request, response, demo, source='home'):
    day = _client_day(request)
    token = None if demo else await _get_token(request, response)
    if not token and not demo and get_session(request):
        raise HTTPException(401, 'Reconnect Google Health to load activities.')
    client = _health_client(token or 'demo', request)
    lower = day - timedelta(days=30)
    age = _client_age(request)
    is_mock = not token
    if is_mock:
        age = age if age is not None else 30
        inputs, steps = (demo_inputs if source == 'strain' else showcase_inputs)(lower, day, client.strain_timezone)
        now = datetime.combine(day, datetime.min.time(), tzinfo=client.strain_timezone) + timedelta(hours=22)
        values = await asyncio.to_thread(calculate_days, lower, day, now, client.strain_timezone, age, client.strain_sex, False, inputs, STRAIN_CONFIG)
        sessions = inputs[1]
        samples = inputs[0]
    else:
        calculated, steps = await asyncio.gather(
            load_strain_days(client, lower, day, datetime.now(timezone.utc), age, STRAIN_CONFIG),
            client.get_daily_steps(lower, day))
        values, sessions = calculated
        samples = None
    return day, client, age, is_mock, values, sessions, steps, samples


@app.get('/api/home/metrics')
async def home_metrics_endpoint(request: Request, response: Response, demo: bool = False):
    day, client, age, is_mock, values, sessions, steps, _ = await _activity_inputs(request, response, demo)
    sleep, health = await asyncio.gather(
        sleep_analytics_endpoint(request=request, response=response, timeframe='W', demo=is_mock),
        asyncio.to_thread(get_mock_health, 'M', day) if is_mock else health_endpoint(request=request, response=response, timeframe='M'))
    snapshots = {when: strain_response(value, values, 'demo' if is_mock else 'connected', age, config=STRAIN_CONFIG)
                 for when, value in values.items()}
    current = values[day]
    activities = [activity_summary(s, current) for s in sorted(sessions, key=lambda s: s['start'])
                  if s['end'] >= current['day_window']['start'] and s['start'] <= current['day_window']['end']]
    health = health.model_dump() if hasattr(health, 'model_dump') else health
    # pulse's wear streak, as of the user's real today; past days show none (the header hides it, as pulse does).
    streak = (None if is_mock or day != _real_today(client.strain_timezone)
              else await pulse_days.wear_streak(client, client.strain_timezone, day))
    return {'is_mock': is_mock, 'date': str(day), 'strain': snapshots[day].model_dump(mode='json'),
            'activities': activities, 'rows': dashboard_rows(sleep, health, values, sessions, steps, snapshots, day),
            'wear_streak': streak}


@app.get('/api/stress')
async def stress_endpoint(request: Request, response: Response, demo: bool = False, days: Literal['7', '28'] = '7'):
    from stress_monitor import stress_monitor
    day, tz = _client_day(request), _client_timezone(request)
    if day > datetime.now(tz).date():
        raise HTTPException(400, 'Stress dates cannot be in the future')
    token = None if demo else await _get_token(request, response)
    response.headers['Cache-Control'] = 'no-store'
    return await stress_monitor(_health_client(token, request) if token else None, day, tz,
                                days=int(days), demo=demo or token is None, age=_client_age(request))


@app.get('/api/activity')
async def activity_endpoint(request: Request, response: Response, id: str, demo: bool = False, source: Literal['home', 'strain'] = 'home'):
    day, client, _, is_mock, values, sessions, _, samples = await _activity_inputs(request, response, demo, source)
    current = values[day]
    session = next((s for s in sessions if activity_id(s) == id and s['end'] >= current['day_window']['start']
                    and s['start'] <= current['day_window']['end']), None)
    if session is None:
        raise HTTPException(404, 'Activity not found for this day.')
    if samples is None:
        samples = await client.get_intraday_heart_rate(day - timedelta(days=2), day + timedelta(days=1), preserve_offset=True)
    return build_activity(session, current, samples, values, sessions, day, is_mock, STRAIN_CONFIG)


@app.get("/api/sleep/heart-rate")
async def sleep_heart_rate_endpoint(
    request: Request, response: Response, night_date: date | None = None, sleep_id: str | None = None,
):
    today = _client_day(request)
    end = night_date or today
    start = end if night_date else end - timedelta(days=9)
    session = get_session(request)
    token = await _get_token(request, response)
    if not token:
        if session:
            raise HTTPException(401, "Reconnect Google Health to refresh sleep data")
        points = mock_stage_points(end, (end - start).days + 1)
        # Demo nights represent completed sleeps even when viewed before their synthetic wake time.
        demo_now = datetime.fromisoformat(f"{today.isoformat()}T23:59:59+00:00")
        point = select_sleep(points, today, sleep_id, now=demo_now)
        return build_sleep_heart_rate(point, mock_sleep_heart_rate_points(point) if point else [], True)
    client = _health_client(token, request)
    point = select_sleep(await client.get_sleep_stage_points(start, end), today, sleep_id)
    if point is None:
        return build_sleep_heart_rate(None, [], False)
    interval = point["sleep"]["interval"]
    readings = await client.get_sleep_heart_rate_points(
        datetime.fromisoformat(interval["startTime"].replace("Z", "+00:00")),
        datetime.fromisoformat(interval["endTime"].replace("Z", "+00:00")),
    )
    return build_sleep_heart_rate(point, readings, False)


@app.get("/api/sleep/stages/typical-ranges")
async def sleep_stage_ranges_endpoint(request: Request, response: Response, days: int = 10):
    if not 1 <= days <= 366:
        raise HTTPException(400, "days must be between 1 and 366")
    today = _client_day(request)
    session = get_session(request)
    token = await _get_token(request, response)
    if not token:
        if session:
            raise HTTPException(401, "Reconnect Google Health to refresh sleep data")
        return {"is_mock": True, "nights": mock_stage_ranges(today, days), 'estimator': 'personal_stage_ranges'}
    client = _health_client(token, request)
    nights = await sync_stage_ranges(client, today - timedelta(days=days - 1), today)
    return {"is_mock": False, "nights": nights, 'estimator': 'personal_stage_ranges'}


@app.get("/api/sleep/stress", response_model=SleepStressHistoryResponse)
async def sleep_stress_endpoint(
    request: Request, response: Response, days: int = 7,
    timeframe: Literal["W", "M", "6M"] | None = None,
):
    if not 1 <= days <= 31:
        raise HTTPException(status_code=400, detail="days must be between 1 and 31")
    today = _client_day(request)
    start = range_start(today, timeframe) if timeframe else today - timedelta(days=days - 1)
    requested_days = (today - start).days + 1
    had_session = get_session(request) is not None
    token = await _get_token(request, response)
    if not token:
        if had_session:
            raise HTTPException(status_code=401, detail="Reconnect Google Health to refresh sleep data")
        nights = mock_sleep_stress_history(today, requested_days)
        return {"is_mock": True, "range_start": start.isoformat(),
                "range_end": today.isoformat(),
                "nights": nights, "totals": summarize_nights(nights)}
    anchor = os.getenv("SLEEP_STRESS_HRV_ANCHOR")
    if anchor not in ("start", "end"):
        anchor = None
    nights = await compute_connected_sleep_stress(_health_client(token, request), start, today, anchor)
    return {"is_mock": False, "range_start": start.isoformat(),
            "range_end": today.isoformat(), "nights": nights,
            "totals": summarize_nights(nights)}


@app.get("/api/strain/analytics")
async def strain_analytics_endpoint(
    request: Request, response: Response, timeframe: Literal["W", "M", "6M"] = "W",
    metric: Literal["strain", "zones_1_3", "zones_4_5", "strength", "steps"] = "strain",
    end_date: Optional[date] = None, demo: bool = False,
):
    today = _client_day(request)
    end = end_date or today
    if end > today:
        raise HTTPException(400, "Cannot request a future Strain period.")
    start = strain_range_start(end, timeframe, metric)
    lower = min(strain_range_start(start - timedelta(days=1), timeframe, metric), end - timedelta(days=30))
    token = None if demo else await _get_token(request, response)
    if not token and not demo and get_session(request):
        raise HTTPException(401, "Reconnect Google Health to refresh Strain data.")
    client = _health_client(token or "demo", request)
    age, is_mock = _client_age(request), not token
    if is_mock:
        # Explicit synthetic profile, distinct from missing connected age.
        age = age if age is not None else 30
        inputs, steps = demo_inputs(lower, end, client.strain_timezone)
        now = datetime.combine(end, datetime.min.time(), tzinfo=client.strain_timezone) + timedelta(hours=22)
    else:
        now = datetime.now(timezone.utc)
        calculated, steps = await asyncio.gather(load_strain_days(client, lower, end, now, age, STRAIN_CONFIG), client.get_daily_steps(lower, end))
        values, sessions = calculated
    if is_mock:
        values = calculate_days(lower, end, now, client.strain_timezone, age, client.strain_sex,
                            False if is_mock else client.strain_sex_defaulted, inputs, STRAIN_CONFIG, client.account_key if token else None)
    recovery = demo_recovery_percent(end, _client_age(request)) if is_mock else (await _compute_connected_recovery(client, end, age)).score
    current = strain_response(values[end], values, "demo" if is_mock else "connected", age, recovery, STRAIN_CONFIG)
    if is_mock:
        _, sessions, _, _ = inputs
    history = [strain_day(day, [], sessions, strain_response(value, values, current.mode, age, config=STRAIN_CONFIG), steps.get(day))
               for day, value in values.items()]
    result = build_strain_analytics(history, current, start, end, timeframe, metric, is_mock, today)
    if metric == "steps":
        # pulse's 7,000-step goal: the current run, the longest over a year and days met of the last 30.
        goal_steps = steps if is_mock else await client.get_daily_steps(end - timedelta(days=2 * pulse_scoring.STEP_SPAN - 1), end)
        result["steps_goal"] = pulse_scoring.steps_goal(goal_steps, end, end == _real_today(_client_timezone(request)))
    return result


@app.get("/api/training-load")
async def training_load_endpoint(request: Request, response: Response, demo: bool = False):
    """Effort x minutes per workout (rated, else estimated from Strain): this week vs usual.

    Not page-cached: a new effort rating must show at once.
    """
    import training_load
    end = _client_day(request)
    start = end - timedelta(days=training_load.CHART_DAYS + 27)
    token = None if demo else await _get_token(request, response)
    if not token and not demo and get_session(request):
        raise HTTPException(401, "Reconnect Google Health to refresh training load.")
    client = _health_client(token or "demo", request)
    age, ratings = _client_age(request), []
    if token:
        values, _ = await load_strain_days(client, start, end, datetime.now(timezone.utc), age, STRAIN_CONFIG)
        if _is_postgres(client):
            ratings = (await pg_source.run(user_inputs.efforts, client.user_id, start, end))['ratings']
    else:
        age = age if age is not None else 30
        inputs, _ = demo_inputs(start, end, client.strain_timezone)
        now = datetime.combine(end, datetime.min.time(), tzinfo=client.strain_timezone) + timedelta(hours=22)
        values = calculate_days(start, end, now, client.strain_timezone, age, client.strain_sex, False, inputs, STRAIN_CONFIG)
    worn = {day for day, value in values.items() if value.get('coverage', 0) > 0}
    rows = training_load.workout_loads(values, ratings)
    return {'is_mock': not token, 'date': end.isoformat(), **training_load.summarize(rows, worn, end)}


@app.get("/api/strain", response_model=StrainResponse)
async def strain_endpoint(request: Request, response: Response, date: Optional[date] = None, demo: bool = False):
    target = date or _client_day(request)
    if target > _client_day(request):
        raise HTTPException(400, "Cannot request a future Strain day.")
    token = None if demo else await _get_token(request, response)
    if not token and not demo and get_session(request):
        raise HTTPException(401, "Reconnect Google Health to refresh Strain data.")
    client = _health_client(token or "demo", request)
    age = _client_age(request)
    if not token:
        age = 30 if age is None else age
        start = target - timedelta(days=27)
        inputs, _ = demo_inputs(start, target, client.strain_timezone)
        now = datetime.combine(target, datetime.min.time(), tzinfo=client.strain_timezone) + timedelta(hours=22)
        values = calculate_days(start, target, now, client.strain_timezone, age, client.strain_sex, False, inputs, STRAIN_CONFIG)
        return strain_response(values[target], values, "demo", age, demo_recovery_percent(target, _client_age(request)), STRAIN_CONFIG)
    current, recovery = await asyncio.gather(_compute_real_strain(client, target, age), _compute_connected_recovery(client, target, age))
    band = strain_analytics([], target, current.strain, recovery.score, STRAIN_CONFIG)["strain_target"]
    return current.model_copy(update={"analytics": {**current.analytics, "strain_target": band}})


@app.get("/api/health/heart-rate", response_model=HealthHeartRateResponse)
async def health_heart_rate_endpoint(request: Request, response: Response):
    token = await _get_token(request, response)
    if not token:
        mock = get_mock_health(today=_client_day(request))
        return HealthHeartRateResponse(
            date=mock.date, is_mock=True, heart_rate=mock.heart_rate,
            latest_heart_rate=mock.latest_heart_rate,
        )
    today = _client_day(request)
    client = _health_client(token, request)
    samples = await client.get_intraday_heart_rate(today, preserve_offset=True)
    result = build_heart_rate_response(samples, today, False)
    if _is_postgres(client):
        # The day's mean over every stored sample in the 30-230 bpm range.
        valid = [bpm for _, bpm in samples if 30 <= bpm <= 230]
        if valid:
            result.daily_average_bpm = math.fsum(valid) / len(valid)
            result.daily_sample_count = len(valid)
    return result


@app.get("/api/health", response_model=HealthResponse)
async def health_endpoint(
    request: Request, response: Response, timeframe: Literal["W", "M", "6M", "1Y"] = "W"
):
    token = await _get_token(request, response)
    if not token:
        return get_mock_health(timeframe, _client_day(request))
    today = _client_day(request)
    start = range_start(today, timeframe)
    client = _health_client(token, request)
    previous_start = range_start(start - timedelta(days=1), timeframe)
    history = await client.get_health_history(previous_start - timedelta(days=14), today)
    return build_health_response(history, [], start, today, timeframe, False, _client_age(request))


@app.get("/api/sleep/consistency", response_model=SleepTrendResponse)
async def sleep_consistency_endpoint(
    request: Request, response: Response, timeframe: Literal["W", "M", "6M", "1Y"] = "W"
):
    token = await _get_token(request, response)
    if not token:
        return get_mock_sleep_consistency_trend(timeframe, _client_day(request))
    today = _client_day(request)
    start = range_start(today, timeframe)
    client = _health_client(token, request)
    history = await client.get_sleep_trend_history(start - timedelta(days=6), today)
    return build_sleep_trend(history, start, today, timeframe, "consistency", False)


@app.get("/api/sleep/consistency/score", response_model=SleepConsistencyScoreResponse)
async def sleep_consistency_score_endpoint(
    request: Request, response: Response, timeframe: Literal["W", "M", "6M", "Y"] = "W"
):
    today = _client_day(request)
    token = await _get_token(request, response)
    if not token:
        start = range_start(today, timeframe)
        previous_start = range_start(start - timedelta(days=1), timeframe)
        # Seven nights before the first day: its Sleep Regularity Index window.
        points = mock_stage_points(today, (today - previous_start).days + 8)
        observations = sleep_observations(points, today, is_mock=True)
        sri = {date.fromisoformat(day): value for day, value in observation_sri(observations).items()}
        return build_consistency_scores(timing_records(observations), today, timeframe, True, sri)
    start = range_start(today, timeframe)
    previous_start = range_start(start - timedelta(days=1), timeframe)
    client = _health_client(token, request)
    history, sri = await asyncio.gather(
        client.get_main_sleep_timing_history(previous_start - timedelta(days=4), today),
        pulse_days.sri_by_day(client, client.strain_timezone, previous_start, today))
    return build_consistency_scores(history, today, timeframe, False, sri)


@app.get("/api/sleep/efficiency", response_model=SleepTrendResponse)
async def sleep_efficiency_endpoint(
    request: Request, response: Response, timeframe: Literal["W", "M", "6M", "1Y"] = "W"
):
    token = await _get_token(request, response)
    if not token:
        today = _client_day(request)
        start = range_start(today, timeframe)
        points = mock_stage_points(today, (today - start).days + 1)
        records = [r for r in timing_records(sleep_observations(points, today, is_mock=True)) if r["time_asleep_minutes"] is not None]
        return build_sleep_trend(records, start, today, timeframe, "efficiency", True)
    today = _client_day(request)
    start = range_start(today, timeframe)
    client = _health_client(token, request)
    history = await client.get_sleep_trend_history(start, today)
    return build_sleep_trend(history, start, today, timeframe, "efficiency", False)
