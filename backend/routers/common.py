"""Shared request helpers for the Phase 6 routers. main.py is imported lazily (it includes these routers)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import HTTPException, Request, Response


async def connected(request: Request, response: Response, demo: bool = False):
    """The signed-in user's PostgresHealthClient (with the request's Strain profile), or None for demo: asked for, or
    no Google Health session. 401 when a session exists but cannot be used, as the existing screens do."""
    import main
    response.headers['Cache-Control'] = 'no-store'
    if demo:
        return None
    token = await main._get_token(request, response)
    if not token:
        if main.get_session(request):
            raise HTTPException(401, 'Reconnect Google Health to refresh your data')
        return None
    return main._health_client(token, request)


async def owner(request: Request, response: Response) -> int:
    """The Postgres user saving what the user enters (connected accounts only; 401 otherwise)."""
    import main
    response.headers['Cache-Control'] = 'no-store'
    return await main._input_owner(request, response)


def zone(request: Request):
    import main
    return main._client_timezone(request)


def today(request: Request) -> date:
    """The user's real calendar day (today's features never show another day)."""
    import main
    return main._real_today(zone(request))


def age(request: Request) -> Optional[int]:
    import main
    return main._client_age(request)


def header_age(request: Request) -> Optional[int]:
    """The X-User-Age header only (18-100), for demo answers that must not read the stored profile."""
    supplied = request.headers.get('x-user-age')
    return int(supplied) if supplied and supplied.isdigit() and 18 <= int(supplied) <= 100 else None


def strain_config():
    import main
    return main.STRAIN_CONFIG


def check_day(day: date, today_: date, *, max_back: int = 400) -> None:
    if day > today_:
        raise HTTPException(400, 'Journal days cannot be in the future')
    if day < today_ - timedelta(days=max_back):
        raise HTTPException(400, f'Choose a day within the last {max_back} days')


async def outcomes(client, tz, today_: date) -> dict:
    """outcome_days for the connected user, through today (finalizes newly final past days once)."""
    import outcome_days
    return await outcome_days.load(client, tz, today_, datetime.now().timestamp())
