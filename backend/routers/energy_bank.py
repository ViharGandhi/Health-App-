"""GET /api/energy-bank: today's per-minute Energy Bank curve (pulse core/algorithms/energyBank.ts, scoreEnergyBank).

Starts from today's Recovery score (as on the Recovery screen) and last night's hours vs. needed, then drains with
heart-rate load and stress and charges with calm minutes and naps. Today only; nothing stored. Demo: synthetic day."""
from __future__ import annotations

import time

from fastapi import APIRouter, Request, Response

from routers import common

router = APIRouter()


@router.get('/api/energy-bank')
async def energy_bank(request: Request, response: Response, demo: bool = False):
    import main
    import pulse_days
    import pulse_today
    from pg_source import run
    client = await common.connected(request, response, demo)
    tz, today = common.zone(request), common.today(request)
    now = time.time()
    if client is None:
        return {'date': today.isoformat(), 'timezone': str(tz), **pulse_today.demo_energy(today, tz, now)}
    age = common.age(request)
    debt = await pulse_days.sleep_debt(client, today, age)
    inputs = await run(pulse_today.read_inputs, client.user_id, today, tz)
    resting = await run(pulse_today.read_resting_hr, client.user_id, today)
    days = await pulse_days.load(client, tz, today, now, minutes_for=[today])
    day = days.get(today)
    recovery = (await main._compute_connected_recovery(client, today, age)).score
    main_sleep = next((m for m in reversed(inputs['mains']) if m['day'] == today), None)
    result = pulse_today.energy(today=today, tz=tz, now=now, recovery=recovery, main=main_sleep,
                                need_hours=debt.need_hours, minute_hr=day.minute_hr if day else None,
                                stress_minutes=day.stress_minutes if day else None, resting_hr=resting,
                                max_hr=pulse_today.strain_max_hr(client.strain_hr_max, age), naps=inputs['naps'],
                                workouts=inputs['workouts'])
    return {'is_mock': False, 'date': today.isoformat(), 'timezone': str(tz), **result}
