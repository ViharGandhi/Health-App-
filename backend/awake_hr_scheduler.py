"""The 22:00 awake heart-rate job for every account the sync worker serves.

Every five minutes it calculates, for each user with a live Google grant, yesterday's awake
heart rate and, after 22:00 in the user's stored time zone, today's, unless an `ok` result is saved. A day waits
until its heart rate, sleep and exercise have synced past 22:00 (awake_heart_rate.collect_awake_hr).
"""
import asyncio
from datetime import datetime, time, timedelta, timezone
import logging
from zoneinfo import ZoneInfo

from awake_heart_rate import collect_awake_hr, read_baseline

INTERVAL_S = 300


def _accounts(conn):
    """(user id, stored zone name) for everyone with a live grant."""
    from sync.worker import user_time_zone
    users = [row[0] for row in conn.execute('SELECT user_id FROM oauth_tokens WHERE revoked_at IS NULL ORDER BY user_id')]
    return [(user, user_time_zone(conn, user)) for user in users]


def due_days(now, tz):
    """Yesterday repairs today's score; today supplies tomorrow's after 22:00."""
    today = now.astimezone(tz).date()
    days = [today - timedelta(days=1)]
    if now >= datetime.combine(today, time(22), tzinfo=tz):
        days.append(today)
    return days


async def run_due(now=None):
    from pg_source import PostgresHealthClient, run
    now = now or datetime.now(timezone.utc)
    for user, zone in await run(_accounts):
        tz = ZoneInfo(zone)
        client = PostgresHealthClient(user)
        client.strain_timezone = tz
        for day in due_days(now, tz):
            saved = await run(read_baseline, user, day, tz)
            if saved and saved['status'] == 'ok':
                continue
            try:
                await collect_awake_hr(client, day, now=now)
            except ValueError:
                continue  # not synced past 22:00 yet: the next pass retries


async def scheduler_loop():
    while True:
        try:
            await run_due()
        except Exception as error:  # noqa: BLE001 - a failed pass never stops the loop
            # No payloads, tokens or health values in logs.
            logging.getLogger('uvicorn.error').warning('Awake HR job failed (%s); retrying in five minutes',
                                                       type(error).__name__)
        await asyncio.sleep(INTERVAL_S)
