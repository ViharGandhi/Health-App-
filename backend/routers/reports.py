"""Weekly and monthly reports (pulse core/algorithms/reports.ts; server/queries/reports.ts).

GET /api/reports: the archive of stored weeks and months, newest first. GET /api/reports/{period}: one report
(YYYY-Www or YYYY-MM). A finished period is built once and stored (report_store); the sync worker does that after
each run, and a visit does it too for periods that became final since. Nothing is recomputed per request.
Demo: synthetic outcomes, built in memory, nothing read or stored."""
from __future__ import annotations

import re
from datetime import date
from functools import lru_cache

from fastapi import APIRouter, HTTPException, Request, Response

from routers import common

router = APIRouter()

PERIOD = re.compile(r'^\d{4}-(W\d{2}|\d{2})$')


@lru_cache(maxsize=4)
def _demo(today: date) -> tuple[dict, dict]:
    """(reports by period, strain by ISO day) for the demo, as of `today`."""
    import outcome_days
    import pulse_features as pf
    import pulse_today
    outcomes, entries = pulse_today.demo_outcomes(today)
    rows = outcome_days.report_rows(outcomes)
    impacts = pf.journal_impact(entries, outcome_days.impact_outcomes(outcomes), today)
    reports = {}
    for period in pf.report_periods(rows):
        start, end = pf.period_bounds(period)
        if end < today and start >= min(outcomes):
            reports[period] = pf.build_report(period, rows, impacts)
    return reports, {d.isoformat(): o.strain for d, o in outcomes.items()}


async def _stored(request: Request, response: Response, demo: bool) -> tuple[bool, dict, dict]:
    import report_store
    from pg_source import run
    client = await common.connected(request, response, demo)
    if client is None:
        reports, strain = _demo(common.today(request))
        return True, reports, strain
    tz, today = common.zone(request), common.today(request)
    outcomes = await common.outcomes(client, tz, today)
    reports = await run(report_store.finalize_ready, client.user_id, today, outcomes)
    return False, reports, {d.isoformat(): o.strain for d, o in outcomes.items()}


@router.get('/api/reports')
async def reports_archive(request: Request, response: Response, demo: bool = False):
    import report_store
    is_mock, reports, _ = await _stored(request, response, demo)
    return {'is_mock': is_mock, **report_store.archive(reports)}


@router.get('/api/reports/{period}')
async def report(period: str, request: Request, response: Response, demo: bool = False):
    import report_store
    if not PERIOD.match(period):
        raise HTTPException(400, 'Period must be YYYY-Www or YYYY-MM')
    is_mock, reports, strain = await _stored(request, response, demo)
    view = report_store.view(reports, period, strain)
    if view is None:
        raise HTTPException(404, 'No report for this period')
    return {'is_mock': is_mock, **view}

