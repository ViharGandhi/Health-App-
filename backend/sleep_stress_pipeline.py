"""Read, adapt, score and (with a configured HRV anchor) save connected sleep stress nights."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json

from health_reader import HealthReader
from sleep_stress import NightWindows, adapt_google_hr, adapt_google_hrv, adapt_google_sleep, prepare_night, score_night


def save_night(conn, user_id: int, result: dict, source: NightWindows) -> None:
    """Upserts a night's result and replaces the windows it was scored from."""
    with conn.transaction():
        conn.execute(
            'INSERT INTO sleep_stress_results (user_id, sleep_id, night_date, computed_at, algo_version, payload) '
            'VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (user_id, sleep_id) DO UPDATE SET '
            'night_date = excluded.night_date, computed_at = excluded.computed_at, '
            'algo_version = excluded.algo_version, payload = excluded.payload',
            (user_id, result['sleep_id'], date.fromisoformat(str(result['night_date'])),
             datetime.fromisoformat(result['computed_at']), result['algo_version'], json.dumps(result)))
        conn.execute('DELETE FROM sleep_stress_windows WHERE user_id = %s AND sleep_id = %s', (user_id, result['sleep_id']))
        for window in source.windows:
            conn.execute('INSERT INTO sleep_stress_windows (user_id, sleep_id, start_at, end_at, stage, ln_hrv, hr, minutes) '
                         'VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
                         (user_id, result['sleep_id'], window.start_utc, window.end_utc, window.stage, window.ln_hrv,
                          window.hr, window.minutes))


def saved_night(conn, user_id: int, sleep_id: str) -> dict | None:
    row = conn.execute('SELECT payload FROM sleep_stress_results WHERE user_id = %s AND sleep_id = %s',
                       (user_id, sleep_id)).fetchone()
    return row[0] if row else None


async def compute_connected_sleep_stress(
    client: HealthReader, start: date, end: date, anchor: str | None,
) -> list[dict]:
    """Scores start..end. With a configured anchor each night is saved for the client's user (when it has one)."""
    raw_sleep, raw_hrv, raw_hr = await client.get_sleep_stress_points(start - timedelta(days=14), end)
    samples = [adapt_google_hr(point) for point in raw_hr]
    candidates = {}
    for candidate in ((anchor,) if anchor else ("start", "end")):
        windows = adapt_google_hrv(raw_hrv, candidate)
        candidates[candidate] = sorted((prepare_night(adapt_google_sleep(point), windows, samples)
                          for point in raw_sleep), key=lambda item: item.night.end_utc)
    prepared = candidates[anchor or "start"]
    nights = []
    for item in prepared:
        if start <= item.night.night_date <= end and not item.night.nap:
            scored = score_night(item, prepared)
            scored["alignment_verified"] = anchor is not None
            scored['anchor_verification'] = 'operator_configured' if anchor else 'unconfigured'
            if anchor:
                if getattr(client, 'user_id', None) is not None:
                    from pg_source import run
                    await run(save_night, client.user_id, scored, item)
            else:
                other = next(n for n in candidates["end"] if n.night.sleep_id == item.night.sleep_id)
                alternative = score_night(other, candidates["end"])
                scored["nights_available"] = min(scored["nights_available"], alternative["nights_available"])
                scored["baseline"]["nights_used"] = scored["nights_available"]
                scored["valid_minutes"] = min(scored["valid_minutes"], alternative["valid_minutes"])
                scored["coverage"] = min(scored["coverage"], alternative["coverage"])
                if alternative["status"] == "insufficient_baseline":
                    scored["status"] = "insufficient_baseline"
                elif scored["status"] == "ok":
                    scored["status"] = "timing_unverified"
                for key in ("stress_pct", "stressed_minutes", "stressed_hours", "peak_level", "mean_level", "hrv_only_minutes"):
                    scored[key] = None
                scored["episodes"] = []
                scored["confidence"] = "low"
                scored['withheld_reason'] = 'hrv_anchor_unconfigured'
            nights.append(scored)
    return nights
