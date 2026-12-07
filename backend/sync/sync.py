"""Google source: per type, a 180-day first backfill walked oldest first with "N of 180 days" progress in
sync_state, then a trailing re-fetch every run.

Ported from pulse src/server/sources/google/sync.ts (https://github.com/adityaongit/pulse, PolyForm
Noncommercial 1.0.0). Writes are upserts that only touch a row whose values differ, so an unchanged
re-fetch is a no-op, `changed` is honest, and only days whose inputs actually changed land in intraday_dirty.

Deletions: `list` returns a window whole or raises, so within a list window we hold exactly what Google
returns. A sleep session, exercise or band HR sample there that Google left out was deleted in Fitbit; it is
removed and its day marked dirty. Rows outside the window are never touched. This assumes Google omits
deleted points; a tombstone shape would need a filter in map.py.

Each type runs on its own: a failure records the GoogleError's safe message (status and code, never a body
or token) in its sync_state row and the next type carries on. A chunk's rows and its cursor commit in one
transaction, so an interrupted backfill resumes where it stopped (the worker passes an autocommit
connection; `db.transaction()` blocks are the commit units).

Ojas additions (each marked below): the `heart-rate-variability` and `activity-level` jobs, the sleep
resting-HR step after the jobs, offsets and the other 0001 columns our calculators read. Not ported:
pulse's Journal › Log import (importLog) and its logged-entry tables, which this app does not have.
"""
from __future__ import annotations

import logging
import threading
import time as _time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Optional

import httpx
from psycopg import sql
from psycopg.types.json import Jsonb

from sync import samples
from sync.catalogue import DATA_TYPES
from sync.client import GoogleClient, TimeWindow, local_windows, prune_raw_payloads
from sync.map import (DAILY_TYPES, EXTRA_TYPES, map_activity_levels, map_daily, map_exercises, map_extra, map_heart_rate,
                      map_height, map_hrv, map_records, map_rollup, map_sleep, map_steps_minutes)
from sync.oauth import Google, GoogleError
from sync.time import add_days, local_day, local_midnight, to_datetime, to_unix

log = logging.getLogger('ojas.sync')

BACKFILL_DAYS = 180
# The sync_state row for the paired-device check; its last_error holds NO_PAIRED_DEVICE while the account has none.
DEVICES_KEY = 'paired-devices'
NO_DEVICE_ERROR = f'[google] {DEVICES_KEY}: NO_PAIRED_DEVICE'
# daily-*, sleep, exercise, sample types and rollups re-fetch this many local days before synced_through.
OVERLAP_DAYS = 3
# Sleep and exercise re-fetch further back: a session deleted in Google Health is only pruned when its window is
# listed again, and people delete a stray workout or nap days later.
SESSION_OVERLAP_DAYS = 30
# heart-rate and steps re-fetch from synced_through minus this.
INTRADAY_OVERLAP_S = 3600
# The live heart-rate pull re-fetches from the newest stored sample minus this.
LIVE_OVERLAP_S = 600
# Ojas addition: our stress monitor reads 14 days of activity levels (stressmon baselines.window_days).
ACTIVITY_LEVEL_DAYS = 14
# Ojas addition: the sync_state row of the sleep resting-HR step.
SLEEP_RHR_KEY = 'sleep-rhr'


@dataclass(frozen=True)
class Job:
    key: str
    kind: str  # daily | rollup | extra | records | sleep | exercise | hr | steps | height | hrv | activity_level
    type: str
    backfill_days: int = BACKFILL_DAYS


# Shown-only extras. heart-rate's roll-up gets its own key: "heart-rate" is the sample list.
EXTRA_JOBS = [Job('heart-rate-daily' if t == 'heart-rate' else t, 'extra', t) for t in EXTRA_TYPES] + [
    Job('electrocardiogram', 'records', 'electrocardiogram'),
    Job('irregular-rhythm-notification', 'records', 'irregular-rhythm-notification'),
    Job('height', 'height', 'height'),
]
EXTRA_JOB_KEYS = {j.key for j in EXTRA_JOBS}

# Cheap types first, so a first connect shows daily data long before heart rate (~1,300 requests) is done.
JOBS = [
    *(Job(t, 'daily', t) for t in DAILY_TYPES),
    Job('sleep', 'sleep', 'sleep'),
    Job('exercise', 'exercise', 'exercise'),
    Job('total-calories', 'rollup', 'total-calories'),
    Job('steps-daily', 'rollup', 'steps'),  # daily totals; "steps" below is per minute
    Job('steps', 'steps', 'steps'),
    # Score inputs from roll-ups; "rollup" sets `changed`.
    Job('time-in-heart-rate-zone', 'rollup', 'time-in-heart-rate-zone'),
    # Personal ranges (rhr/hrv) are not fetched: the API answers UNSUPPORTED_DATA_TYPE_ACTION to a roll-up on the
    # daily types (checked on a real account, 2026-10-03).
    Job('heart-rate', 'hr', 'heart-rate'),
    # Ojas addition: Recovery's 5-minute HRV in main-sleep windows (after sleep, which it reads).
    Job('heart-rate-variability', 'hrv', 'heart-rate-variability'),
    # Ojas addition: activity levels for our stress monitor, 14 days back.
    Job('activity-level', 'activity_level', 'activity-level', ACTIVITY_LEVEL_DAYS),
    # Last, so the scored data lands first; each fails on its own (a scope granted later, a 400 on a new type).
    *EXTRA_JOBS,
]


def _now_ms() -> float:
    return _time.time() * 1000


def minute(s: int) -> int:
    return (s // 60) * 60


def day_after(end: int, tz: str) -> str:
    """The exclusive civil end day for a window ending at `end`: the day after, unless `end` is a local midnight."""
    d = local_day(end, tz)
    return d if local_midnight(d, tz) == end else add_days(d, 1)


def days_in(w: TimeWindow, tz: str) -> int:
    """Local days a window touches."""
    return (date.fromisoformat(local_day(w.end - 1, tz)) - date.fromisoformat(local_day(w.start, tz))).days + 1


def heart_rate(client: GoogleClient, win: TimeWindow) -> dict:
    """A window's band heart rate, mapped page by page so only the samples are held, never a day of raw points."""
    hr: dict = {}

    def on_page(points: list) -> None:
        hr.update(map_heart_rate(points, client.tz))
    client.list_each('heart-rate', win.start, win.end, on_page)
    return hr


# --- Writes -----------------------------------------------------------------------------------------

CHUNK = 1000

# Column adapters per table: unix seconds -> timestamptz, 'YYYY-MM-DD' -> date, dict/list -> jsonb.
# Column names in SQL always come from here or the mappers, never from Google.
_TABLES = {
    'daily_metrics': {'ts': (), 'date': ('day',), 'json': ('hr_zones',)},
    'sleep_sessions': {'ts': ('start_at', 'end_at'), 'date': ('day',), 'json': ('raw',)},
    'exercises': {'ts': ('start_at', 'end_at'), 'date': ('day',), 'json': ('raw',)},
    'daily_values': {'ts': (), 'date': (), 'json': ()},
    'health_records': {'ts': ('ts',), 'date': ('day',), 'json': ('data',)},
    'hrv_samples': {'ts': ('ts',), 'date': (), 'json': ('raw',)},
    'activity_level_intervals': {'ts': ('start_at', 'end_at'), 'date': (), 'json': ()},
}
# Tables with an updated_at column, refreshed when a row changes (kept out of the comparison).
_UPDATED_AT = {'daily_metrics', 'sleep_sessions', 'exercises'}


def _adapt(table: str, col: str, v):
    spec = _TABLES[table]
    if v is None:
        return None
    if col in spec['ts']:
        return to_datetime(v)
    if col in spec['date']:
        return date.fromisoformat(v)
    if col in spec['json']:
        return Jsonb(v)
    return v


def _plain(v):
    """A RETURNING value back in the mappers' terms."""
    if isinstance(v, datetime):
        return to_unix(v)
    if isinstance(v, date):
        return v.isoformat()
    return v


def upsert(db, table: str, key: list[str], user_id: int, rows: list[dict], guard: Optional[str] = None) -> list[dict]:
    """Multi-row upsert of the user's rows on `key` (user_id leads it), updating a row only when a value differs
    (`IS DISTINCT FROM`, so an unchanged re-fetch writes nothing). Rows with the same key: the last wins. Returns
    the rows actually inserted or updated (their key columns). `guard`: an extra SQL condition on the stored row."""
    if not rows:
        return []
    by_key: dict[tuple, dict] = {}
    for r in rows:
        by_key[tuple(str(r[k]) for k in key)] = r
    unique = list(by_key.values())
    names: list[str] = []
    for r in unique:
        for k in r:
            if k not in key and k != 'user_id' and k not in names:
                names.append(k)
    cols = ['user_id', *key, *names]
    t = sql.Identifier(table)
    target = sql.SQL(', ').join(sql.Identifier(c) for c in ['user_id', *key])
    returned = sql.SQL(', ').join(sql.Identifier(k) for k in key)
    if names:
        sets = [sql.SQL('{} = excluded.{}').format(sql.Identifier(n), sql.Identifier(n)) for n in names]
        if table in _UPDATED_AT:
            sets.append(sql.SQL('updated_at = now()'))
        differs = sql.SQL('({}) IS DISTINCT FROM ({})').format(
            sql.SQL(', ').join(sql.SQL('{}.{}').format(t, sql.Identifier(n)) for n in names),
            sql.SQL(', ').join(sql.SQL('excluded.{}').format(sql.Identifier(n)) for n in names))
        if guard:
            differs = sql.SQL('{} AND {}').format(differs, sql.SQL(guard))
        conflict = sql.SQL('DO UPDATE SET {} WHERE {}').format(sql.SQL(', ').join(sets), differs)
    else:
        conflict = sql.SQL('DO NOTHING')
    out: list[dict] = []
    for i in range(0, len(unique), CHUNK):
        chunk = unique[i:i + CHUNK]
        values, params = [], []
        for r in chunk:
            cells = []
            for c in cols:
                if c == 'user_id':
                    cells.append(sql.Placeholder())
                    params.append(user_id)
                elif c in r:
                    cells.append(sql.Placeholder())
                    params.append(_adapt(table, c, r[c]))
                else:
                    cells.append(sql.DEFAULT)
            values.append(sql.SQL('({})').format(sql.SQL(', ').join(cells)))
        query = sql.SQL('INSERT INTO {} ({}) VALUES {} ON CONFLICT ({}) {} RETURNING {}').format(
            t, sql.SQL(', ').join(sql.Identifier(c) for c in cols), sql.SQL(', ').join(values), target, conflict,
            returned)
        cur = db.execute(query, params)
        out.extend({k: _plain(v) for k, v in zip(key, row)} for row in cur.fetchall())
    return out


def mark_dirty(db, user_id: int, days) -> None:
    days = sorted(set(days))
    if days:
        db.execute('INSERT INTO intraday_dirty (user_id, day) SELECT %s, unnest(%s::date[]) ON CONFLICT DO NOTHING',
                   (user_id, [date.fromisoformat(d) for d in days]))


class Writer:
    def __init__(self, tz: str, user_id: int):
        self.tz, self.user_id = tz, user_id
        # Local midnight sits on a UTC quarter hour in every zone, so one lookup per 15 minutes is exact.
        self._days: dict[int, str] = {}

    def day_of(self, ts: int) -> str:
        q = ts // 900
        if q not in self._days:
            self._days[q] = local_day(q * 900, self.tz)
        return self._days[q]

    def _daily_rows(self, db, rows: list[dict], dirty: set) -> bool:
        """Upserts nightly and daily rows; a changed day is marked dirty.
        Ojas addition: a sealed day (Recovery already used its inputs, 0001 sealed_at) is never rewritten."""
        written = upsert(db, 'daily_metrics', ['day'], self.user_id, [{**r, 'source': 'google'} for r in rows],
                         guard='daily_metrics.sealed_at IS NULL')
        for r in written:
            dirty.add(r['day'])
        return len(written) > 0

    def _segments(self, db, session_ids: list[str], nxt: list[dict]) -> set[str]:
        """Replaces each session's segments where they differ. Returns the sessions whose segments changed."""
        changed: set[str] = set()
        if not session_ids:
            return changed
        held = [{'session_id': s, 'start_at': to_unix(a), 'end_at': to_unix(b), 'stage': st} for s, a, b, st in db.execute(
            'SELECT session_id, start_at, end_at, stage FROM sleep_segments WHERE user_id = %s AND session_id = ANY(%s) '
            'ORDER BY session_id, start_at', (self.user_id, session_ids)).fetchall()]

        def key(xs: list[dict], sid: str):
            return sorted((s['start_at'], s['end_at'], s['stage']) for s in xs if s['session_id'] == sid)
        for sid in session_ids:
            if key(held, sid) != key(nxt, sid):
                changed.add(sid)
        if not changed:
            return changed
        db.execute('DELETE FROM sleep_segments WHERE user_id = %s AND session_id = ANY(%s)', (self.user_id, list(changed)))
        rows = [s for s in nxt if s['session_id'] in changed]
        for i in range(0, len(rows), CHUNK):
            with db.cursor() as cur:
                cur.executemany(
                    'INSERT INTO sleep_segments (user_id, session_id, start_at, end_at, stage) VALUES (%s, %s, %s, %s, %s)',
                    [(self.user_id, s['session_id'], to_datetime(s['start_at']), to_datetime(s['end_at']), s['stage'])
                     for s in rows[i:i + CHUNK]])
        return changed

    def _prune(self, db, table: str, col: str, win: TimeWindow, keep_ids: set[str]) -> list[str]:
        """Deletes the user's rows of `table` with `col` in the window whose id Google did not return. Returns their days."""
        held = db.execute(sql.SQL('SELECT id, day FROM {} WHERE user_id = %s AND {} >= %s AND {} < %s').format(
            sql.Identifier(table), sql.Identifier(col), sql.Identifier(col)),
            (self.user_id, to_datetime(win.start), to_datetime(win.end))).fetchall()
        gone = [(i, d) for i, d in held if i not in keep_ids]
        if not gone:
            return []
        ids = [i for i, _ in gone]
        db.execute(sql.SQL('DELETE FROM {} WHERE user_id = %s AND id = ANY(%s)').format(sql.Identifier(table)),
                   (self.user_id, ids))
        if table == 'sleep_sessions':
            db.execute('DELETE FROM sleep_segments WHERE user_id = %s AND session_id = ANY(%s)', (self.user_id, ids))
        return [d.isoformat() for _, d in gone]

    def write(self, db, job: Job, points: list, win: TimeWindow) -> bool:
        """Writes a list window's points (or a rollup's) for a job; marks changed days dirty. True when anything changed."""
        dirty: set[str] = set()
        changed = False
        kind = job.kind
        if kind == 'daily':
            changed = self._daily_rows(db, map_daily(job.type, points, self.tz), dirty)
        elif kind == 'rollup':
            changed = self._daily_rows(db, map_rollup(job.type, points), dirty)
        # Extras and records feed no score, so they never set `changed`.
        elif kind == 'extra':
            upsert(db, 'daily_values', ['day', 'key'], self.user_id, map_extra(job.type, points))
        elif kind == 'records':
            upsert(db, 'health_records', ['id'], self.user_id, map_records(job.type, points, self.tz))
        elif kind == 'height':
            h = map_height(points)
            if h:
                changed = len(upsert(db, 'daily_values', ['day', 'key'], self.user_id,
                                     [{'day': 'latest', 'key': 'height_cm', 'value': h['cm']}])) > 0
        elif kind == 'hr':
            return self.write_hr(db, map_heart_rate(points, self.tz), win)
        elif kind == 'steps':
            # Max with the stored minute too: a multi-minute interval that starts before the re-fetch
            # window must not shrink the minutes it spills into.
            steps = map_steps_minutes(points)
            if steps:
                for ts in samples.merge_samples(db, 'steps', self.user_id, win.start, win.end, steps, 'max'):
                    dirty.add(self.day_of(ts))
        elif kind == 'sleep':
            # Sessions feed scoring too, so a changed one marks its day.
            sessions, segs = map_sleep(points, self.tz)
            written = {r['id'] for r in upsert(db, 'sleep_sessions', ['id'], self.user_id, sessions)}
            resegmented = self._segments(db, [s['id'] for s in sessions], segs)
            for s in sessions:
                if s['id'] in written or s['id'] in resegmented:
                    dirty.add(s['day'])
            # Only when every point was readable: a shape change must not read as "all deleted".
            if len(sessions) == len(points):
                dirty.update(self._prune(db, 'sleep_sessions', 'end_at', win, {s['id'] for s in sessions}))
        elif kind == 'exercise':
            rows = map_exercises(points, self.tz)
            # Ojas: 0001 requires end_at > start_at; a zero-length exercise is not stored but still counts as
            # returned, so it neither blocks nor triggers the prune.
            stored = [e for e in rows if e['end_at'] > e['start_at']]
            written = {r['id'] for r in upsert(db, 'exercises', ['id'], self.user_id, stored)}
            for e in stored:
                if e['id'] in written:
                    dirty.add(e['day'])
            # The filter is on civil start time, which is start_at in this zone.
            if len(rows) == len(points):
                dirty.update(self._prune(db, 'exercises', 'start_at', win, {e['id'] for e in rows}))
        elif kind == 'activity_level':
            # Ojas addition.
            dirty.update(self.write_activity_levels(db, points, win))
        mark_dirty(db, self.user_id, dirty)
        return changed or len(dirty) > 0

    def write_hr(self, db, hr: dict, win: TimeWindow) -> bool:
        """Merges a window's band heart rate into hr_days and marks the changed days dirty. True when anything changed."""
        # Only when the window has band HR, so an empty or unreadable answer never wipes a day;
        # a whole window deleted upstream stays.
        if not hr:
            return False
        dirty = {self.day_of(ts) for ts in samples.merge_samples(db, 'hr', self.user_id, win.start, win.end, hr, 'replace')}
        mark_dirty(db, self.user_id, dirty)
        return len(dirty) > 0

    def last_sample(self, db, kind: str) -> Optional[int]:
        """The user's newest stored intraday sample, unix seconds: the last offset of the newest day row."""
        table = samples.TABLES[kind]
        row = db.execute(
            f"SELECT (bucket - date '1970-01-01') * 86400 + offsets[array_length(offsets, 1)] FROM {table} "
            f"WHERE user_id = %s ORDER BY bucket DESC LIMIT 1", (self.user_id,)).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    # --- Ojas additions ---------------------------------------------------------------------------

    def fetch_hrv(self, db, client: GoogleClient, win: TimeWindow, recent_from: int = 0) -> list[tuple[str, int, int, list]]:
        """Ojas addition: the 5-minute HRV points of each main sleep ending in the window (sleep is windowed on its
        end, as the sleep job is): (day, start, end, points). Only nights ending from `recent_from` on, or with no
        stored samples yet (a night that arrived late), are listed. Fetched before the chunk's transaction opens."""
        nights = db.execute(
            'SELECT s.day, s.start_at, s.end_at FROM sleep_sessions s WHERE s.user_id = %s AND s.is_main '
            'AND s.end_at >= %s AND s.end_at < %s AND (s.end_at >= %s OR NOT EXISTS ('
            'SELECT 1 FROM hrv_samples h WHERE h.user_id = s.user_id AND h.ts >= s.start_at AND h.ts < s.end_at)) '
            'ORDER BY s.end_at',
            (self.user_id, to_datetime(win.start), to_datetime(win.end), to_datetime(recent_from))).fetchall()
        return [(d.isoformat(), to_unix(a), to_unix(b), client.list('heart-rate-variability', to_unix(a), to_unix(b)))
                for d, a, b in nights]

    def write_hrv(self, db, nights: list[tuple[str, int, int, list]]) -> bool:
        """Ojas addition: each night's HRV samples, upserted if changed; within a night that returned readable
        samples, samples Google no longer returns are deleted (an empty answer deletes nothing, as for heart
        rate). Never compacted."""
        dirty: set[str] = set()
        for day, start, end, points in nights:
            mapped = map_hrv(points, self.tz)
            rows = [r for ts, r in mapped.items() if start <= ts < end]
            written = upsert(db, 'hrv_samples', ['ts'], self.user_id, rows)
            if written:
                dirty.add(day)
            if rows and len(mapped) == len(points):
                gone = db.execute('DELETE FROM hrv_samples WHERE user_id = %s AND ts >= %s AND ts < %s AND NOT ts = ANY(%s)',
                                  (self.user_id, to_datetime(start), to_datetime(end),
                                   [to_datetime(r['ts']) for r in rows])).rowcount
                if gone:
                    dirty.add(day)
        mark_dirty(db, self.user_id, dirty)
        return len(dirty) > 0

    def write_activity_levels(self, db, points: list, win: TimeWindow) -> set[str]:
        """Ojas addition: activity-level intervals, upserted if changed; intervals starting in the window that Google
        no longer returns are deleted when every point was readable. Returns the changed local days."""
        rows = map_activity_levels(points, self.tz)
        days = {self.day_of(r['start_at']) for r in upsert(db, 'activity_level_intervals', ['start_at'], self.user_id, rows)}
        if len(rows) == len(points):
            gone = db.execute(
                'DELETE FROM activity_level_intervals WHERE user_id = %s AND start_at >= %s AND start_at < %s '
                'AND NOT start_at = ANY(%s) RETURNING start_at',
                (self.user_id, to_datetime(win.start), to_datetime(win.end),
                 [to_datetime(r['start_at']) for r in rows])).fetchall()
            days.update(self.day_of(to_unix(r[0])) for r in gone)
        return days


# --- Sync state -------------------------------------------------------------------------------------

_STATE_COLS = {'synced_through', 'backfill_days_done', 'backfill_days_total', 'last_attempt_at', 'last_success_at',
               'last_error'}
_STATE_TS = {'synced_through', 'last_attempt_at', 'last_success_at'}


def set_state(db, user_id: int, key: str, **patch) -> None:
    cols = [c for c in patch if c in _STATE_COLS]
    values = [to_datetime(patch[c]) if c in _STATE_TS else patch[c] for c in cols]
    sets = [sql.SQL('{} = excluded.{}').format(sql.Identifier(c), sql.Identifier(c)) for c in cols]
    sets.append(sql.SQL('updated_at = now()'))
    db.execute(sql.SQL('INSERT INTO sync_state (user_id, data_type{}) VALUES (%s, %s{}) '
                       'ON CONFLICT (user_id, data_type) DO UPDATE SET {}').format(
        sql.SQL('').join(sql.SQL(', {}').format(sql.Identifier(c)) for c in cols),
        sql.SQL('').join(sql.SQL(', %s') for _ in cols),
        sql.SQL(', ').join(sets)), [user_id, key, *values])


def get_state(db, user_id: int, key: str) -> Optional[dict]:
    row = db.execute('SELECT synced_through, backfill_days_done, backfill_days_total FROM sync_state '
                     'WHERE user_id = %s AND data_type = %s', (user_id, key)).fetchone()
    if row is None:
        return None
    return {'synced_through': to_unix(row[0]), 'backfill_days_done': row[1], 'backfill_days_total': row[2]}


# --- Source -----------------------------------------------------------------------------------------

class GoogleSource:
    """pulse's createGoogleSource. `now` is milliseconds; `http`, `sleep` and `now` are passed to the client."""

    def __init__(self, google: Google, time_zone: str, http: Optional[httpx.Client] = None,
                 sleep: Optional[Callable[[float], None]] = None, now: Callable[[], float] = _now_ms,
                 log_: logging.Logger = log, cancel: Optional[threading.Event] = None):
        self.google, self.tz, self.http, self.sleep, self.now, self.log = google, time_zone, http, sleep, now, log_
        self.cancel = cancel

    def _now_s(self) -> int:
        return int(self.now() // 1000)

    def _client(self, db, user_id: int, **kw) -> GoogleClient:
        extra = {'sleep': self.sleep} if self.sleep is not None else {}
        return GoogleClient(db, user_id, self.google, self.tz, http=self.http, now=self.now, cancel=self.cancel,
                            **extra, **kw)

    def pull(self, db, user_id: int) -> dict:
        if db.execute('SELECT 1 FROM oauth_tokens WHERE user_id = %s', (user_id,)).fetchone() is None:
            return {'changed': False}  # not connected yet
        client = self._client(db, user_id)  # one per run: it holds the rate limiter
        w = Writer(self.tz, user_id)
        run = {'changed': False}

        # A Google Health profile with no paired device imports 180 empty days; say so instead. Only a clear "none"
        # sets it and a clear "some" clears it; an error or an unknown shape keeps the last answer.
        try:
            devices = client.paired_devices()
            if devices != 'unknown':
                set_state(db, user_id, DEVICES_KEY, last_attempt_at=self._now_s(), last_success_at=self._now_s(),
                          last_error=NO_DEVICE_ERROR if devices == 'none' else None)
        except Exception as err:  # noqa: BLE001 - logged safely, never fatal
            self.log.error(err.message if isinstance(err, GoogleError) else '[sync] pairedDevices: internal error')

        for job in JOBS:
            set_state(db, user_id, job.key, last_attempt_at=self._now_s())
            try:
                self._sync_job(db, client, w, user_id, job, run)
                set_state(db, user_id, job.key, last_success_at=self._now_s(), last_error=None)
            except Exception as err:  # noqa: BLE001 - each job fails on its own
                safe = err.message if isinstance(err, GoogleError) else f'[sync] {job.key}: internal error'
                set_state(db, user_id, job.key, last_error=safe)
                self.log.error(safe if isinstance(err, GoogleError) else f'[sync] {job.key} failed: {type(err).__name__}')
        # Ojas addition: our sleep resting HR, once per main sleep, after heart rate has landed.
        self._sleep_rhr(db, user_id)
        prune_raw_payloads(db, user_id, self._now_s())  # every run, so the archive stays bounded
        return {'changed': run['changed']}

    def _sync_job(self, db, client: GoogleClient, w: Writer, user_id: int, job: Job, run: dict) -> None:
        tz = self.tz
        st = get_state(db, user_id, job.key)
        t = self._now_s()
        today = local_day(t, tz)
        fresh = st is None or st['synced_through'] is None
        total = job.backfill_days
        backfilling = fresh or (st['backfill_days_done'] or 0) < (st['backfill_days_total'] or total)
        done = 0 if fresh else (st['backfill_days_done'] or 0)

        if fresh:
            from_s = local_midnight(add_days(today, 1 - total), tz)  # today is the last backfill day
            set_state(db, user_id, job.key, backfill_days_done=0, backfill_days_total=total)
        elif backfilling:
            from_s = st['synced_through']  # the last committed chunk's end
        else:
            through = st['synced_through']
            # Ojas: the HRV job walks the sessions' 30 days too, so a night that arrives late still gets its HRV.
            overlap = SESSION_OVERLAP_DAYS if job.kind in ('sleep', 'exercise', 'hrv') else OVERLAP_DAYS
            from_s = local_midnight(add_days(local_day(through, tz), -overlap), tz)
            if job.kind in ('hr', 'steps'):
                # From the last sample too, not just the cursor, so a band that uploads hours late is not
                # lost behind a 1-hour overlap.
                last = w.last_sample(db, job.kind)
                last = float('inf') if last is None else last
                from_s = max(from_s, minute(int(min(through, last + 1)) - INTRADAY_OVERLAP_S))

        # heart-rate one local day at a time, each page mapped as it arrives: a day can be 86k points.
        chunk_days = 1 if job.kind == 'hr' else DATA_TYPES[job.type].max_days
        for win in local_windows(from_s, t, chunk_days, tz):
            hr = heart_rate(client, win) if job.kind == 'hr' else None
            # Ojas addition: the HRV job lists per main sleep in the window rather than the whole window.
            nights = (w.fetch_hrv(db, client, win, local_midnight(add_days(today, -OVERLAP_DAYS), tz))
                      if job.kind == 'hrv' else None)
            if hr is not None or nights is not None:
                points: list = []
            elif job.kind in ('rollup', 'extra'):
                points = client.daily_roll_up(job.type, local_day(win.start, tz), day_after(win.end, tz))
            else:
                points = client.list(job.type, win.start, win.end)
            with db.transaction():
                if hr is not None:
                    wrote = w.write_hr(db, hr, win)
                elif nights is not None:
                    wrote = w.write_hrv(db, nights)
                else:
                    wrote = w.write(db, job, points, win)
                if wrote:
                    run['changed'] = True
                if backfilling:
                    done = min(total, done + days_in(win, tz))
                patch = {'synced_through': win.end}
                if backfilling:
                    patch['backfill_days_done'] = done
                set_state(db, user_id, job.key, **patch)
        if backfilling:
            set_state(db, user_id, job.key, synced_through=t, backfill_days_done=total)

    def _sleep_rhr(self, db, user_id: int) -> None:
        """Ojas addition: our sleep resting HR (sleep_rhr.py, ASLEEP_TIME_WEIGHTED_V1) for each processed main sleep
        whose heart rate has been fetched (the heart-rate cursor is past its end), written once per day."""
        set_state(db, user_id, SLEEP_RHR_KEY, last_attempt_at=self._now_s())
        try:
            written = write_sleep_rhr(db, user_id, self.now)
            set_state(db, user_id, SLEEP_RHR_KEY, last_success_at=self._now_s(), last_error=None)
            if written:
                mark_dirty(db, user_id, written)
        except Exception as err:  # noqa: BLE001 - never fails the run
            set_state(db, user_id, SLEEP_RHR_KEY, last_error=f'[sync] {SLEEP_RHR_KEY}: internal error')
            self.log.error(f'[sync] {SLEEP_RHR_KEY} failed: {type(err).__name__}')

    def pull_heart_rate(self, db, user_id: int) -> None:
        """The live heart-rate view's pull: one heart-rate list from the newest stored sample (less LIVE_OVERLAP_S,
        never before today's local midnight) to now, written as the hr job writes it. sync_state is left alone: the
        full sync's overlap re-reads this stretch anyway. No retries, so a 429 or a revoked grant raises at once."""
        t = self._now_s()
        w = Writer(self.tz, user_id)
        last = w.last_sample(db, 'hr')
        start = max(local_midnight(local_day(t, self.tz), self.tz), minute((last or 0) - LIVE_OVERLAP_S))
        if start >= t:
            return
        win = TimeWindow(start, t)
        hr = heart_rate(self._client(db, user_id, max_tries=1), win)
        with db.transaction():
            w.write_hr(db, hr, win)


def write_sleep_rhr(db, user_id: int, now: Callable[[], float] = _now_ms) -> list[str]:
    """Ojas addition: computes and stores sleep_rhr once for every processed main sleep (with an asleep summary,
    as the old sleep sync required) that has no row yet and whose heart rate is fetched. Returns the days written."""
    from sleep_rhr import calculate_sleep_rhr
    through = get_state(db, user_id, 'heart-rate')
    if through is None or through['synced_through'] is None:
        return []
    pending = db.execute(
        "SELECT s.id, s.day, s.start_at, s.end_at, s.raw FROM sleep_sessions s "
        "WHERE s.user_id = %s AND s.is_main AND s.processed AND s.raw IS NOT NULL AND s.end_at <= %s "
        "AND s.raw -> 'sleep' -> 'summary' ->> 'minutesAsleep' IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM sleep_rhr r WHERE r.user_id = s.user_id AND r.day = s.day) ORDER BY s.day",
        (user_id, to_datetime(through['synced_through']))).fetchall()
    written = []
    for sid, day, start_at, end_at, raw in pending:
        readings = [{'heartRate': {'sampleTime': {'physicalTime': to_datetime(s['ts']).isoformat(),
                                                  'utcOffset': f"{s['utc_offset_min'] * 60}s"},
                                   'beatsPerMinute': s['bpm']}}
                    for s in samples.read_hr(db, user_id, to_unix(start_at), to_unix(end_at))]
        try:
            result = calculate_sleep_rhr(raw, readings)
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            # A night whose raw point our calculator cannot read stays without a row (retried next run).
            log.error(f'[sync] {SLEEP_RHR_KEY}: unreadable sleep ({type(err).__name__})')
            continue
        stored = db.execute(
            'INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) '
            'VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (user_id, day) DO NOTHING RETURNING day',
            (user_id, day, sid, result['method'], Jsonb(result), to_datetime(now() / 1000))).fetchone()
        if stored:
            written.append(day.isoformat())
    return written
