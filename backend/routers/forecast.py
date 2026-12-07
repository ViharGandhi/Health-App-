"""GET /api/recovery/forecast: tomorrow morning's Recovery (pulse core/scoring/forecast.ts, forecastOf).

The series is OUR Recovery: past days from outcome_days (the Recovery trend estimate), today's the Recovery screen's
score; the Recovery calculation itself is untouched. Needs today's score and 14 scored days (today included).
Tonight's planned sleep is the Sleep Planner's full need. Demo: synthetic series, nothing read."""
from __future__ import annotations

from fastapi import APIRouter, Request, Response

from routers import common

router = APIRouter()


@router.get('/api/recovery/forecast')
async def recovery_forecast(request: Request, response: Response, demo: bool = False):
    import main
    import pulse_today
    client = await common.connected(request, response, demo)
    tz, today = common.zone(request), common.today(request)
    if client is None:
        return {'date': today.isoformat(), **pulse_today.demo_forecast(today, tz)}
    age = common.age(request)
    plan, debt, inputs = await pulse_today.load_planner(client, today, tz, age, common.strain_config())
    outcomes = await common.outcomes(client, tz, today)
    past = [o.recovery for d, o in sorted(outcomes.items()) if d < today and o.recovery is not None]
    current = (await main._compute_connected_recovery(client, today, age)).score
    result = pulse_today.forecast(past_recoveries=past, today_recovery=current, strain_by_day=inputs['strain'],
                                  today=today, need_min=plan['need_min'], tonight_need_hours=debt.tonight_need_hours,
                                  need_nights=debt.need_nights)
    return {'is_mock': False, 'date': today.isoformat(), **result}
