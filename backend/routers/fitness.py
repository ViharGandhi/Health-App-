"""Fitness level (pulse core/algorithms/fitnessLevel.ts, FRIEND treadmill norms) and the optional body profile.

GET /api/fitness: the latest VO2 max (a run value within 90 days, else Fitbit's daily estimate) as a percentile and
category for the user's age and sex. Needs the birth date (profile) and the optional sex (body profile).
GET/PUT /api/profile/body: optional sex and weight. They feed the fitness level and Health Age's VO2 max domain, never
Strain (which keeps its own sex setting and its "default male coefficients" note).
Demo: a synthetic VO2 max, nothing read."""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from routers import common

router = APIRouter()


class BodyInput(BaseModel):
    sex: Optional[Literal['female', 'male']] = None
    weight_kg: Optional[float] = None


@router.get('/api/fitness')
async def fitness(request: Request, response: Response, demo: bool = False):
    import pulse_today
    import user_profile
    from pg_source import run
    client = await common.connected(request, response, demo)
    today = common.today(request)
    if client is None:
        return {'date': today.isoformat(), **pulse_today.demo_fitness(common.header_age(request))}
    age = common.age(request)
    vo2 = await run(pulse_today.read_vo2, client.user_id, today)
    body = await run(user_profile.body, client.user_id)
    return {'is_mock': False, 'date': today.isoformat(), **pulse_today.fitness(vo2, age, body['sex'])}


@router.get('/api/profile/body')
async def body_profile(request: Request, response: Response):
    import user_profile
    from pg_source import run
    user = await common.owner(request, response)
    return await run(user_profile.body, user)


@router.put('/api/profile/body')
async def body_profile_save(body: BodyInput, request: Request, response: Response):
    import user_profile
    from pg_source import run
    user = await common.owner(request, response)
    try:
        return await run(user_profile.save_body, user, body.sex, body.weight_kg)
    except ValueError as error:
        raise HTTPException(400, str(error))
