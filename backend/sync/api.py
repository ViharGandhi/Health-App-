"""Sync endpoints (Ojas): "Sync now" and per-type progress.

POST /api/sync is pulse's POST /sync (src/app/sync/route.ts): a forced run that waits up to 60 s.
GET /api/sync/status reports sync_state per type and, like pulse's GET /status, asks for an on-open sync
(skipped when the last run finished under 5 minutes ago). The user is the signed-in Google Health account.
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from sync import worker

router = APIRouter(prefix='/api/sync', tags=['sync'])


def _health_user_id(request: Request) -> Optional[str]:
    from auth import get_session
    session = get_session(request) or {}
    value = session.get('health_user_id')
    return value if isinstance(value, str) and value else None


def _user_id(health_user_id: str) -> Optional[int]:
    from pg.db import pool
    from sync.oauth import user_id_for
    with pool().connection() as conn:
        return user_id_for(conn, health_user_id)


def _status_rows(user_id: int) -> dict:
    from pg.db import pool
    from sync.oauth import missing_scopes
    with pool().connection() as conn:
        grant = conn.execute('SELECT revoked_at FROM oauth_tokens WHERE user_id = %s', (user_id,)).fetchone()
        rows = conn.execute(
            'SELECT data_type, synced_through, backfill_days_done, backfill_days_total, last_attempt_at, '
            'last_success_at, last_error FROM sync_state WHERE user_id = %s ORDER BY data_type', (user_id,)).fetchall()
        missing = missing_scopes(conn, user_id)
    iso = (lambda t: t.isoformat() if t is not None else None)
    return {
        'connected': grant is not None and grant[0] is None,
        'revoked': grant is not None and grant[0] is not None,
        'missing_scopes': missing,
        'types': [{'type': r[0], 'synced_through': iso(r[1]), 'backfill_days_done': r[2], 'backfill_days_total': r[3],
                   'last_attempt_at': iso(r[4]), 'last_success_at': iso(r[5]), 'last_error': r[6]} for r in rows],
    }


@router.post('')
async def sync_now(request: Request):
    w = worker.current()
    if w is None:
        return JSONResponse({'ok': False, 'error': 'The sync worker isn’t running'}, status_code=503)
    health_user_id = _health_user_id(request)
    if health_user_id is None:
        return JSONResponse({'detail': 'Not signed in'}, status_code=401)
    user_id = await asyncio.to_thread(_user_id, health_user_id)
    if user_id is None:
        return JSONResponse({'detail': 'No stored Google grant; sign in again'}, status_code=409)
    return await asyncio.to_thread(worker.sync_and_wait, user_id)


@router.get('/status')
async def sync_status(request: Request):
    health_user_id = _health_user_id(request)
    if health_user_id is None:
        return JSONResponse({'detail': 'Not signed in'}, status_code=401)
    w = worker.current()
    if w is None:
        return {'enabled': False, 'connected': False, 'revoked': False, 'missing_scopes': [], 'types': [],
                'running': False, 'last_run_at': None, 'last_success_at': None, 'last_error': None}
    user_id = await asyncio.to_thread(_user_id, health_user_id)
    if user_id is None:
        return {'enabled': True, 'connected': False, 'revoked': False, 'missing_scopes': [], 'types': [],
                'running': False, 'last_run_at': None, 'last_success_at': None, 'last_error': None}
    w.request_sync(user_id)
    rows = await asyncio.to_thread(_status_rows, user_id)
    return {'enabled': True, **rows, **w.state_of(user_id)}
