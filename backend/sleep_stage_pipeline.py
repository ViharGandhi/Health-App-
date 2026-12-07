"""Stored sleeps -> per-night stage stats -> personal ranges, saved in Postgres per user.

sleep_stage_sessions keeps each sleep's stage statistics; sleep_stage_results the night's comparison with the
personal ranges, recomputed from every stored night on each sync. Unchanged results keep their computed_at.
"""

from dataclasses import replace
from datetime import date, datetime, timezone
import json

from provider_payload import payload_boundary
from sleep_selection import main_sleep_key
from sleep_stage_ranges import (
    DEFAULT_CONFIG, ALGO_VERSION, STAGES, METRICS, adapt_google_sleep, score_stages, stage_stats, stats_from_dict,
    stats_to_dict,
)


@payload_boundary
async def sync_stage_ranges(client, start: date, end: date, config=DEFAULT_CONFIG):
    """Recomputes the user's stage ranges from every stored sleep up to `end`; returns the results for start..end.

    Reads are local, so the whole history is re-read each time: nights that the sync's backfill stores later
    (oldest first) still enter the baseline."""
    from pg_source import run
    points = await client.get_sleep_stage_points(None, end)
    observations = []
    for point in points:
        platform = point.get("dataSource", {}).get("platform")
        if platform and platform != "FITBIT":
            continue  # Do not pool another platform's stage classifications with Fitbit.
        night = adapt_google_sleep(point)
        if night.night_date > end or night.end_utc > datetime.now(timezone.utc):
            continue
        stats, state = stage_stats(night, config)
        observations.append((night, stats, state))
    await run(save_sessions, client.user_id, observations, None, end, config)
    return await run(results, client.user_id, start, end)


def save_sessions(conn, user_id, observations, start: date | None, end: date, config=DEFAULT_CONFIG):
    """Replaces the stored wake-date slice start..end (all up to `end` when start is None) with `observations`, then
    recomputes every result, all in one transaction. Corrections that lose their stages drop the old stats; deleted
    or moved sessions disappear from the replaced slice."""
    with conn.transaction():
        conn.execute('DELETE FROM sleep_stage_sessions WHERE user_id = %s AND night_date <= %s '
                     'AND (%s::date IS NULL OR night_date >= %s::date)', (user_id, end, start, start))
        for night, stats, state in observations:
            conn.execute(
                'INSERT INTO sleep_stage_sessions (user_id, sleep_id, night_date, start_at, end_at, main_sleep, state, stats) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (user_id, sleep_id) DO UPDATE SET '
                'night_date = excluded.night_date, start_at = excluded.start_at, end_at = excluded.end_at, '
                'main_sleep = excluded.main_sleep, state = excluded.state, stats = excluded.stats',
                (user_id, night.sleep_id, night.night_date, night.start_utc, night.end_utc, night.main_sleep, state,
                 json.dumps(stats_to_dict(stats)) if stats else None))
        rows = conn.execute('SELECT sleep_id, night_date, start_at, end_at, main_sleep, state, stats '
                            'FROM sleep_stage_sessions WHERE user_id = %s ORDER BY night_date, end_at, sleep_id',
                            (user_id,)).fetchall()
        by_date = {}
        for row in rows:
            if row[5] not in ("nap_excluded", "short_sleep_excluded"):
                by_date.setdefault(row[1], []).append(row)
        selected = []
        for sessions in by_date.values():
            candidates = [(main_sleep_key(r[4], r[2], r[3], r[0]), r) for r in sessions]
            candidates = [(key, row) for key, row in candidates if key is not None]
            if candidates:
                selected.append(max(candidates, key=lambda item: item[0])[1])
        stats = []
        for row in selected:
            if row[6]:
                item = stats_from_dict(row[6])
                # Persist stage minutes; the denominator is recomputed consistently on both sides.
                asleep = sum(item.minutes[s] for s in ("light", "deep", "rem"))
                if asleep < config.min_sleep_hours * 60:
                    continue
                total = sum(item.minutes[s] for s in STAGES) if config.denominator == "time_in_bed" else asleep
                stats.append(replace(item, total_minutes=total, denominator=config.denominator,
                                     pct={s: None if s == "awake" and config.denominator == "time_asleep"
                                          else 100 * item.minutes[s] / total for s in METRICS}))
        previous = {sleep_id: payload for sleep_id, payload in conn.execute(
            'SELECT sleep_id, payload FROM sleep_stage_results WHERE user_id = %s', (user_id,))}
        conn.execute('DELETE FROM sleep_stage_results WHERE user_id = %s', (user_id,))
        for row in selected:
            item = next((s for s in stats if s.sleep_id == row[0]), None)
            result = score_stages(item, stats, config) if item else {
                "sleep_id": row[0], "night_date": row[1].isoformat(),
                "status": "short_sleep_excluded" if row[6] else row[5], "stages": {},
                "algo_version": ALGO_VERSION, "denominator": config.denominator,
            }
            # Compare as stored (JSON), so an unchanged result keeps its computed_at.
            result = json.loads(json.dumps(result))
            old = previous.get(row[0], {})
            timestamp = old.get("computed_at") if {k: v for k, v in old.items() if k != "computed_at"} == result else None
            result["computed_at"] = timestamp or datetime.now(timezone.utc).isoformat()
            conn.execute('INSERT INTO sleep_stage_results (user_id, sleep_id, night_date, payload) VALUES (%s, %s, %s, %s)',
                         (user_id, row[0], row[1], json.dumps(result)))


def results(conn, user_id, start: date, end: date):
    return [payload for (payload,) in conn.execute(
        'SELECT payload FROM sleep_stage_results WHERE user_id = %s AND night_date BETWEEN %s AND %s '
        'ORDER BY night_date, sleep_id', (user_id, start, end))]
