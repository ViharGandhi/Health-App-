"""GET /api/sleep/planner: tonight's sleep need and the bedtimes for 100 / 85 / 70 % of it (pulse sleepPlanner.ts).
Computed on read for the user's real today; nothing stored. Demo: synthetic nights, nothing read."""
from __future__ import annotations

from fastapi import APIRouter, Request, Response

from routers import common

router = APIRouter()


@router.get('/api/sleep/planner')
async def sleep_planner(request: Request, response: Response, demo: bool = False):
    import pulse_today
    client = await common.connected(request, response, demo)
    tz, today = common.zone(request), common.today(request)
    if client is None:
        return {'date': today.isoformat(), 'timezone': str(tz), **pulse_today.demo_planner(today, tz)}
    plan, debt, _ = await pulse_today.load_planner(client, today, tz, common.age(request), common.strain_config())
    return {'is_mock': False, 'date': today.isoformat(), 'timezone': str(tz), **plan}
