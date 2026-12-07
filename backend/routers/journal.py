"""The behaviour journal (pulse server/actions/journal.ts, server/queries/journal.ts, core/algorithms/journalImpact.ts).

GET /api/journal?day: pulse's default behaviours with the day's answers, a 30-day strip and the strongest effect so far.
PUT /api/journal {day, tag, value}: one Yes / No answer (null clears it); connected accounts only.
GET /api/journal/insights?metric: each behaviour's effect on next-day Recovery, HRV (SD) or hours vs. needed, with
a 90 % interval, once it has 5 days with and 5 without it. Demo: synthetic answers and outcomes, nothing read."""
from __future__ import annotations

from datetime import date
from functools import lru_cache
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from routers import common

router = APIRouter()


class JournalInput(BaseModel):
    day: date
    tag: str
    value: Optional[bool] = None


@lru_cache(maxsize=4)
def _demo(today: date) -> tuple[list, list]:
    """(entries, impacts) for the demo, as of `today`."""
    import outcome_days
    import pulse_features as pf
    import pulse_today
    outcomes, entries = pulse_today.demo_outcomes(today)
    return entries, pf.journal_impact(entries, outcome_days.impact_outcomes(outcomes), today)


async def _impacts(client, request: Request) -> list:
    import journal_store
    import outcome_days
    from pg_source import run
    tz, today = common.zone(request), common.today(request)
    outcomes = await common.outcomes(client, tz, today)
    return await run(journal_store.impact, client.user_id, today, outcome_days.impact_outcomes(outcomes))


@router.get('/api/journal')
async def journal(request: Request, response: Response, day: Optional[date] = None, demo: bool = False):
    import journal_store
    from pg_source import run
    client = await common.connected(request, response, demo)
    today = common.today(request)
    day = day or today
    common.check_day(day, today)
    if client is None:
        entries, impacts = _demo(today)
        return {'is_mock': True, **journal_store.journal_view(entries, day, today), 'teaser': journal_store.teaser(impacts)}
    view = await run(journal_store.journal_day, client.user_id, day, today)
    return {'is_mock': False, **view, 'teaser': journal_store.teaser(await _impacts(client, request))}


@router.put('/api/journal')
async def journal_save(body: JournalInput, request: Request, response: Response):
    import journal_store
    from pg_source import run
    user = await common.owner(request, response)
    today = common.today(request)
    common.check_day(body.day, today)
    try:
        await run(journal_store.save_entry, user, body.day, body.tag, body.value)
    except ValueError as error:
        raise HTTPException(400, str(error))
    return await run(journal_store.journal_day, user, body.day, today)


@router.get('/api/journal/insights')
async def journal_insights(request: Request, response: Response,
                           metric: Literal['recovery', 'hrv_z', 'sleep_perf'] = 'recovery', demo: bool = False):
    import journal_store
    client = await common.connected(request, response, demo)
    if client is None:
        _, impacts = _demo(common.today(request))
        return {'is_mock': True, **journal_store.insights(impacts, metric)}
    return {'is_mock': False, **journal_store.insights(await _impacts(client, request), metric)}

