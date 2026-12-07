"""Web Push subscriptions (pulse src/app/push/route.ts). The sync worker sends the alerts (feature_jobs.py).

GET /api/push/public-key: the VAPID application server key (generated once into backend/.env).
PUT /api/push/subscription {endpoint, keys: {p256dh, auth}}: subscribe this browser (connected accounts only).
DELETE /api/push/subscription {endpoint}: unsubscribe it."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from routers import common

router = APIRouter()


class PushKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscriptionInput(BaseModel):
    endpoint: str
    keys: PushKeys


class PushEndpointInput(BaseModel):
    endpoint: str


def _valid_keys(keys: PushKeys) -> bool:
    import web_push
    try:
        public, secret = web_push.unb64u(keys.p256dh), web_push.unb64u(keys.auth)
    except (ValueError, TypeError):
        return False
    return len(public) == 65 and public[0] == 4 and len(secret) == 16


@router.get('/api/push/public-key')
async def push_public_key(response: Response):
    import web_push
    response.headers['Cache-Control'] = 'no-store'
    return {'public_key': web_push.public_key()}


@router.put('/api/push/subscription')
async def push_subscribe(body: PushSubscriptionInput, request: Request, response: Response):
    import web_push
    from pg_source import run
    user = await common.owner(request, response)
    if not web_push.valid_endpoint(body.endpoint):
        raise HTTPException(400, 'Unsupported push service')
    if not _valid_keys(body.keys):
        raise HTTPException(400, 'Invalid push subscription keys')
    await run(web_push.save_subscription, user, body.endpoint, body.keys.p256dh, body.keys.auth)
    return {'subscribed': True}


@router.delete('/api/push/subscription')
async def push_unsubscribe(body: PushEndpointInput, request: Request, response: Response):
    import web_push
    from pg_source import run
    user = await common.owner(request, response)
    await run(web_push.remove_subscription, user, body.endpoint)
    return {'subscribed': False}
