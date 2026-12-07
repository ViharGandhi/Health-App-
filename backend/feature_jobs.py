"""After each sync-worker run: finalize the day outcomes and reports (Phase 6), then send the day's notifications.

Ported in part from pulse src/server/worker.ts (recompute, then notifyRecovery / notifyBrief) and src/server/push.ts.
Notifications (Web Push, web_push.py), each at most once per user and local day, only to subscribed browsers:
- recovery: "Recovery ready" once last night is scored (today's main sleep and daily HRV stored and the Recovery
  estimate available). The body carries no number: the worker has no request, so the score it could compute may
  differ from the screen's (device-set max HR or age); the tap opens Recovery.
- bedtime: about 30 minutes before tonight's Sleep Planner bedtime for 100 % of the need (sent between 45 and 15
  minutes before it, so a late cycle never fires it after bedtime). Not in pulse; asked for by Ojas.
- sync: "Ojas can't sync" when Google access is lost (pulse notifySyncProblem), from sync/worker.py.
pulse's coach brief alert is not ported (Ojas has no coach).
Everything runs in the user's stored time zone, with the stored birth date, sex and no device max HR; Strain is
loaded without finalizing anything. Never raises: a failed job must not fail a sync run.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

log = logging.getLogger('ojas.features')

BEDTIME_EARLIEST_S = 45 * 60
BEDTIME_LATEST_S = 15 * 60

RECOVERY_PAYLOAD = {'title': 'Recovery ready', 'body': 'Last night is scored. Open Recovery to see today’s score.',
                    'url': '/recovery', 'tag': 'recovery'}
BEDTIME_PAYLOAD = {'title': 'Time to wind down',
                   'body': 'Your Sleep Planner bedtime for all of tonight’s sleep need is in about 30 minutes.',
                   'url': '/sleep', 'tag': 'bedtime'}
SYNC_PAYLOAD = {'title': 'Ojas can’t sync', 'body': 'Google access was lost. Open Settings to reconnect.',
                'url': '/connect', 'tag': 'sync'}


def _run(function, *args):
    from pg_source import run
    return run(function, *args)


def _zone(conn, user_id: int) -> str:
    from sync.worker import user_time_zone
    return user_time_zone(conn, user_id)


def _strain_client(user_id: int, tz, profile: Optional[dict]):
    """A PostgresHealthClient that computes Strain as a request without headers would, and never finalizes it."""
    from pg_source import PostgresHealthClient
    client = PostgresHealthClient(user_id, persist_strain=False)
    sex = (profile or {}).get('sex')
    sex = {'male': 'm', 'female': 'f'}.get(sex) or (os.getenv('USER_SEX') or '').lower() or None
    client.strain_timezone, client.strain_hr_max = tz, None
    client.strain_sex, client.strain_sex_defaulted = (sex if sex in ('m', 'f') else 'm'), sex not in ('m', 'f')
    return client


def evening_of(now: float, tz):
    """The local day whose evening the bedtime belongs to: today, or yesterday before noon (a bedtime after
    midnight belongs to the evening before). The bedtime reminder is planned and claimed on this day."""
    local = datetime.fromtimestamp(now, tz)
    return local.date() if local.hour >= 12 else local.date() - timedelta(days=1)


async def bedtime_due(user_id: int, tz, now: float) -> bool:
    """True inside the reminder window before the evening's 100 % bedtime (the Sleep Planner as of that day)."""
    import outcome_days
    import pulse_today
    import user_profile
    from strain import StrainConfig
    today = evening_of(now, tz)
    profile = await _run(user_profile.profile, user_id, today)
    age = outcome_days.age_on(profile, today)
    plan, _, _ = await pulse_today.load_planner(_strain_client(user_id, tz, profile), today, tz, age,
                                                StrainConfig.from_env(os.environ),
                                                datetime.fromtimestamp(now, timezone.utc))
    if plan['state'] != 'ready' or not plan['plans']:
        return False
    midnight = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=tz).timestamp()
    bedtime = midnight + plan['plans'][0]['bedtime_min'] * 60
    return bedtime - BEDTIME_EARLIEST_S <= now <= bedtime - BEDTIME_LATEST_S


def _has_main_sleep(conn, user_id: int, day) -> bool:
    return conn.execute('SELECT 1 FROM sleep_sessions WHERE user_id = %s AND is_main AND day = %s LIMIT 1',
                        (user_id, day)).fetchone() is not None


def _sent(conn, user_id: int, day) -> set:
    return {k for (k,) in conn.execute('SELECT kind FROM push_log WHERE user_id = %s AND day = %s', (user_id, day))}


async def _after_run(user_id: int, changed: bool, now: float, http=None) -> None:
    import outcome_days
    import report_store
    import web_push
    from pg_source import PostgresHealthClient
    tz = ZoneInfo(await _run(_zone, user_id))
    today = datetime.fromtimestamp(now, tz).date()
    client = PostgresHealthClient(user_id)
    client.strain_timezone = tz
    outcomes = None
    if changed:
        outcome_days.forget_recent(user_id)
        outcomes = await outcome_days.load(client, tz, today, now)
        await _run(report_store.finalize_ready, user_id, today, outcomes)
    if not await _run(web_push.subscriptions, user_id):
        return
    sent = await _run(_sent, user_id, today)
    if 'recovery' not in sent and await _run(_has_main_sleep, user_id, today):
        if outcomes is None:
            outcomes = await outcome_days.load(client, tz, today, now)
        o = outcomes.get(today)
        if o is not None and o.recovery is not None and o.hrv is not None:
            await _run(web_push.notify, user_id, 'recovery', today, RECOVERY_PAYLOAD, http)
    evening = evening_of(now, tz)
    if evening != today:
        sent = await _run(_sent, user_id, evening)
    if 'bedtime' not in sent and await bedtime_due(user_id, tz, now):
        await _run(web_push.notify, user_id, 'bedtime', evening, BEDTIME_PAYLOAD, http)


_local = threading.local()


def _loop() -> asyncio.AbstractEventLoop:
    """One event loop per worker thread, kept between runs (the per-loop caches in pulse_days, strain_days and
    outcome_days stay bounded by the worker's threads instead of growing with every run)."""
    loop = getattr(_local, 'loop', None)
    if loop is None or loop.is_closed():
        loop = _local.loop = asyncio.new_event_loop()
    return loop


def after_run(user_id: int, changed: bool, now: Optional[float] = None, http=None) -> None:
    """The worker's hook (a worker thread without a running event loop). Never raises."""
    try:
        _loop().run_until_complete(_after_run(user_id, changed, _time.time() if now is None else now, http))
    except Exception as err:  # noqa: BLE001
        log.error('[features] user %s: %s', user_id, type(err).__name__)


def notify_sync_problem(db, user_id: int, now: Optional[float] = None, http=None) -> None:
    """pulse notifySyncProblem: once per local day when Google access is lost. Never raises."""
    import web_push
    try:
        day = datetime.fromtimestamp(_time.time() if now is None else now, ZoneInfo(_zone(db, user_id))).date()
        web_push.notify(db, user_id, 'sync', day, SYNC_PAYLOAD, http)
    except Exception as err:  # noqa: BLE001
        log.error('[features] user %s sync alert: %s', user_id, type(err).__name__)
