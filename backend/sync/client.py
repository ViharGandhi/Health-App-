"""Google Health API v4 client: local-day windows, pagination, a 4 req/s limiter, retries, and the raw archive.

Ported from pulse src/server/sources/google/client.ts (https://github.com/adityaongit/pulse,
PolyForm Noncommercial 1.0.0). Pulse's note: "Pattern from Hælan's api/client.ts,
store/rawArchive.ts and sync/windows.ts (AGPL-3.0)."

Times are unix seconds and days are local `YYYY-MM-DD`. Errors carry status and code only (see
oauth.py), never a token or a body. `now` is milliseconds and `sleep` takes milliseconds, as in pulse.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import threading
import time as _time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Callable, Optional
from urllib.parse import quote, urlencode

import httpx

from sync.catalogue import DATA_TYPES
from sync.oauth import FETCH_TIMEOUT_MS, Google, GoogleError, error_code, get_access_token, mark_revoked, parse_json
from sync.time import add_days, iso_utc, local_day, local_midnight, to_datetime, wall

API = 'https://health.googleapis.com/v4/users/me/dataTypes'
DEVICES_API = 'https://health.googleapis.com/v4/users/me/pairedDevices'
MIN_GAP_MS = 250  # 4 req/s, under the documented 5 QPS per user
MAX_TRIES = 5  # per request, for 429, 5xx and network failures
BACKOFF_MS = 1000
# Longest Retry-After waited out inside a run. A longer one fails the job now; the next run (15 min) tries again,
# so a quota hit can't hold one run for hours (5 tries x many requests x a long wait).
MAX_WAIT_MS = 60_000
MAX_PAGES = 1000  # a nextPageToken that never advances must not loop forever
# Longest dailyRollUp range: every roll-up-only type uses 14 days (Hælan's probe); a daily type's 90-day list window is not assumed.
ROLLUP_MAX_DAYS = 14


# --- Local days -------------------------------------------------------------------------------------

def ceil_midnight(s: int, tz: str) -> int:
    """The first local midnight at or after `s`."""
    m = local_midnight(local_day(s, tz), tz)
    return m if m >= s else local_midnight(add_days(local_day(s, tz), 1), tz)


# Ojas change: keep only the Fitbit wearable's data. The account also holds Apple Health
# (HEALTH_KIT) and Health Connect data, which measure HRV and sleep differently; mixing them
# would corrupt Recovery's personal baselines. Pulse drops HEALTH_CONNECT for heart rate only.
WEARABLES_FAMILY = 'users/me/dataSourceFamilies/google-wearables'
KEPT_PLATFORMS = {'FITBIT', None}


def fitbit_only(points: list) -> list:
    return [p for p in points
            if not isinstance(p, dict) or (p.get('dataSource') or {}).get('platform') in KEPT_PLATFORMS]


@dataclass(frozen=True)
class TimeWindow:
    start: int
    end: int


def local_windows(from_s: int, to_s: int, max_days: int, tz: str) -> list[TimeWindow]:
    """Splits [from, to) at local midnights into windows of at most `max_days` local days, with no gap or overlap."""
    out: list[TimeWindow] = []
    day = local_day(from_s, tz)
    start = from_s
    while start < to_s:
        day = add_days(day, max_days)
        end = min(to_s, local_midnight(day, tz))
        if end <= start:
            continue  # only in a zone whose midnight falls in a DST gap
        out.append(TimeWindow(start, end))
        start = end
    return out


def _civil_date(day: str) -> dict:
    year, month, d = (int(x) for x in day.split('-'))
    return {'date': {'year': year, 'month': month, 'day': d}}


def build_filter(type_id: str, member: str, w: TimeWindow, tz: str) -> str:
    """`<snake_type>.<member> >= X AND < Y`. Civil members are written in `tz`; `date` rounds the end up to a whole day."""
    field = f"{type_id.replace('-', '_')}.{member}"
    if member == 'date':
        lo, hi = local_day(w.start, tz), local_day(ceil_midnight(w.end, tz), tz)
    elif member == 'interval.civil_start_time':
        lo, hi = (f'{wall(s, tz).day}T{wall(s, tz).time}' for s in (w.start, w.end))
    else:
        lo, hi = iso_utc(w.start), iso_utc(w.end)
    # "Only filtering by start time is supported for ECG", and only with >= (dataPoints.list reference).
    if type_id == 'electrocardiogram':
        return f'{field} >= "{lo}"'
    return f'{field} >= "{lo}" AND {field} < "{hi}"'


# --- Raw archive ------------------------------------------------------------------------------------

def archive_page(db, user_id: int, type_id: str, range_start: int, range_end: int, body: str, fetched_at: int) -> bool:
    """Stores a page gzipped, keyed by (user, type, range, sha256 of the body). Re-storing an unchanged page is a
    no-op. Returns True when a row was inserted."""
    body_hash = hashlib.sha256(body.encode()).hexdigest()
    row = db.execute(
        'INSERT INTO raw_payloads (user_id, type, range_start, range_end, body_hash, gz_body, fetched_at) '
        'VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id',
        (user_id, type_id, to_datetime(range_start), to_datetime(range_end), body_hash, gzip.compress(body.encode()),
         to_datetime(fetched_at))).fetchone()
    return row is not None


# --- Paired devices ---------------------------------------------------------------------------------

def parse_paired_devices(body: str) -> str:
    """A `pairedDevices.list` body as "some", "none" or "unknown". The documented shape is
    `{ pairedDevices: [...], nextPageToken? }`, and proto3 JSON drops an empty list, so `{}` is "none".
    Anything else is "unknown", never "none": a shape change must not tell a person their band is missing."""
    j = parse_json(body)
    if not isinstance(j, dict):
        return 'unknown'
    rest = dict(j)
    devices = rest.pop('pairedDevices', [])
    if not isinstance(devices, list):
        return 'unknown'
    if devices:
        return 'some'
    return 'unknown' if rest else 'none'


# Raw pages are evidence for schema drift and the input for re-mapping recent data, not a backup:
# 7 days covers the 3-day re-fetch overlap and a recent mapper fix, and bounds the table at a week of fetches.
RAW_RETENTION_DAYS = 7

# Intraday types are not archived: a day of heart rate is ~8 pages, the bulk of the archive, and their samples are kept as-is.
# Ojas addition: heart-rate-variability is kept as-is in hrv_samples.raw, so it is not archived either.
UNARCHIVED = {'heart-rate', 'steps', 'heart-rate-variability'}


def prune_raw_payloads(db, user_id: int, now_s: int) -> int:
    """Deletes the user's archived pages fetched more than RAW_RETENTION_DAYS before `now_s`. Returns the count."""
    return db.execute('DELETE FROM raw_payloads WHERE user_id = %s AND fetched_at < %s',
                      (user_id, to_datetime(now_s - RAW_RETENTION_DAYS * 86_400))).rowcount


# --- Client -----------------------------------------------------------------------------------------

def _now_ms() -> float:
    return _time.time() * 1000


def _sleep_ms(ms: float) -> None:
    _time.sleep(ms / 1000)


class GoogleClient:
    """Create one per sync run: the 4 req/s limiter lives in the instance.

    `max_tries`: attempts per request for 429, 5xx and network failures. 1: fail fast, no waiting (the live
    heart-rate pull).
    """

    def __init__(self, db, user_id: int, google: Google, time_zone: str, http: Optional[httpx.Client] = None,
                 sleep: Callable[[float], None] = _sleep_ms, now: Callable[[], float] = _now_ms,
                 max_tries: int = MAX_TRIES, cancel: Optional[threading.Event] = None):
        self.db, self.user_id, self.google, self.tz = db, user_id, google, time_zone
        self.http = http or httpx.Client()
        self.sleep, self.now, self.max_tries = sleep, now, max_tries
        # Ojas addition: set when the app shuts down, so a long backfill stops at its next request (the worker's
        # threads are joined at exit). The committed chunks stay; the next run resumes from them.
        self.cancel = cancel
        self._next_slot = 0.0

    def _throttle(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise GoogleError('cancelled')
        t = self.now()
        wait = max(0.0, self._next_slot - t)
        self._next_slot = max(t, self._next_slot) + MIN_GAP_MS
        if wait:
            self.sleep(wait)

    def _retry_after_ms(self, header: Optional[str]) -> Optional[float]:
        if not header:
            return None
        if re.fullmatch(r'\d+', header.strip()):
            return int(header.strip()) * 1000
        try:
            return parsedate_to_datetime(header).timestamp() * 1000 - self.now()
        except (TypeError, ValueError, IndexError, OverflowError):
            return None

    def request(self, url: str, where: str, body: Optional[str] = None, once: bool = False) -> str:
        """The 200 body. One forced refresh on 401, then `auth_revoked`; 429 waits Retry-After; 5xx backs off.
        `once`: a write that is not safe to repeat, so only 429 (never processed) is retried."""
        tries = 0  # failed attempts that may be retried: 429, 5xx, network
        refreshed = False
        force = False  # set for the one attempt right after a 401
        while True:
            token = get_access_token(self.db, self.user_id, self.google, http=self.http, now=self.now, force=force)
            force = False
            self._throttle()
            try:
                headers = {'authorization': f'Bearer {token}'}
                if body:
                    headers['content-type'] = 'application/json'
                res = self.http.request('POST' if body else 'GET', url, headers=headers, content=body,
                                        timeout=FETCH_TIMEOUT_MS / 1000)
                # Inside the try: a body cut off mid-read is a network failure too.
                if res.is_success:
                    return res.text
            except httpx.HTTPError:
                tries += 1
                if once or tries >= self.max_tries:
                    raise GoogleError('network', None, where) from None
                self.sleep(BACKOFF_MS * 2 ** (tries - 1))
                continue
            status = res.status_code
            if status == 401:
                if refreshed:
                    mark_revoked(self.db, self.user_id, self.now())
                    raise GoogleError('auth_revoked', status, where)
                refreshed = force = True
                continue
            if status == 429 or (status >= 500 and not once):
                tries += 1
                if tries < self.max_tries:
                    after = self._retry_after_ms(res.headers.get('retry-after')) if status == 429 else None
                    if after is not None and after > MAX_WAIT_MS:
                        raise GoogleError(error_code(parse_json(res.text)) or 'http_429', status, where)
                    self.sleep(min(MAX_WAIT_MS, max(0, after if after is not None else BACKOFF_MS * 2 ** (tries - 1))))
                    continue
            raise GoogleError(error_code(parse_json(res.text)) or f'http_{status}', status, where)

    @staticmethod
    def _read_page(body: str, key: str, where: str) -> tuple[list, Optional[str]]:
        """Parses a 200 body; one that is not the expected envelope is an error, never "no data"."""
        j = parse_json(body)
        if not isinstance(j, dict):
            raise GoogleError('bad_response', 200, where)
        points = j.get(key, [])
        if not isinstance(points, list):
            raise GoogleError('bad_response', 200, where)
        nxt = j.get('nextPageToken')
        return points, (nxt if isinstance(nxt, str) and nxt else None)

    def _fetched_at(self) -> int:
        return int(self.now() // 1000)

    @staticmethod
    def _read_operation(body: str, where: str) -> tuple[bool, Optional[dict]]:
        """A write's `Operation`: `{ done: true, response: DataPoint }`. There is no operations.get to poll,
        so an unfinished one is returned as is. A failed one raises its error code."""
        op = parse_json(body)
        if not isinstance(op, dict):
            raise GoogleError('bad_response', 200, where)
        if op.get('error'):
            raise GoogleError(error_code({'error': op['error']}) or 'operation_failed', 200, where)
        response = op.get('response')
        return op.get('done') is True, (response if isinstance(response, dict) else None)

    def paired_devices(self) -> str:
        """Whether the account has a paired device (`users.pairedDevices.list`, one page). Not archived."""
        return parse_paired_devices(self.request(f'{DEVICES_API}?pageSize=1', 'pairedDevices'))

    def list_each(self, type_id: str, from_s: int, to_s: int, on_page: Callable[[list], None]) -> None:
        """Every data point of `type_id` in [from, to), one page at a time to `on_page`, split into local-day windows
        of at most the type's `max_days`, every page archived (except intraday types)."""
        t = DATA_TYPES[type_id]
        if not t.member:
            raise GoogleError('unsupported_action', None, f'{type_id} list')
        for w in local_windows(from_s, to_s, t.max_days, self.tz):
            flt = build_filter(type_id, t.member, w, self.tz)
            # The archive range is the window's whole local days, so a re-fetch of a partial day keeps
            # the same key and an unchanged body dedupes. Exact times are inside the body.
            range_start = local_midnight(local_day(w.start, self.tz), self.tz)
            range_end = ceil_midnight(w.end, self.tz)
            page_token: Optional[str] = None
            pages = 0
            while True:
                pages += 1
                if pages > MAX_PAGES:
                    raise GoogleError('too_many_pages', None, type_id)
                q = {'filter': flt, 'pageSize': str(t.page_size)}
                if page_token:
                    q['pageToken'] = page_token
                body = self.request(f'{API}/{type_id}/dataPoints?{urlencode(q)}', type_id)
                # Before parsing: a changed shape is kept as evidence.
                if type_id not in UNARCHIVED:
                    archive_page(self.db, self.user_id, type_id, range_start, range_end, body, self._fetched_at())
                points, page_token = self._read_page(body, 'dataPoints', type_id)
                on_page(fitbit_only(points))
                if not page_token:
                    break

    def list(self, type_id: str, from_s: int, to_s: int) -> list:
        """Every data point of `type_id` in [from, to), in API order. Memory holds the whole range."""
        out: list = []
        self.list_each(type_id, from_s, to_s, out.extend)
        return out

    def create(self, type_id: str, point: dict) -> Optional[str]:
        """`dataPoints.create`: writes one data point and returns its name, or None when Google has not finished.
        Unused in this app (pulse uses it for Journal › Log)."""
        where = f'{type_id} create'
        done, response = self._read_operation(
            self.request(f'{API}/{type_id}/dataPoints', where, json.dumps(point), True), where)
        name = (response or {}).get('name')
        return name if done and isinstance(name, str) and name else None

    def batch_delete(self, type_id: str, names: list[str]) -> None:
        """`dataPoints.batchDelete` for names `create` returned, under `users/me`. Unused in this app."""
        where = f'{type_id} batchDelete'
        body = json.dumps({'names': [re.sub(r'^users/[^/]+/', 'users/me/', n) for n in names]})
        self._read_operation(self.request(f'{API}/{type_id}/dataPoints:batchDelete', where, body), where)

    def exists(self, type_id: str, name: str) -> bool:
        """Whether Google still has a data point (`dataPoints.get`). Only a 404 is "no". Unused in this app."""
        point_id = quote(name[name.rfind('/') + 1:], safe='')
        try:
            self.request(f'{API}/{type_id}/dataPoints/{point_id}', f'{type_id} get')
            return True
        except GoogleError as err:
            if err.status == 404:
                return False
            raise

    def daily_roll_up(self, type_id: str, from_day: str, to_day: str) -> list:
        """`rollupDataPoints` for civil days [from_day, to_day) (exclusive end), in ranges of at most the type's
        `max_days` (and ROLLUP_MAX_DAYS). One POST per range: rollups do not paginate. Days with no data are omitted."""
        t = DATA_TYPES[type_id]
        if not t.daily_roll_up:
            raise GoogleError('unsupported_action', None, f'{type_id} dailyRollUp')
        out: list = []
        day = from_day
        while day < to_day:
            step = min(t.max_days, ROLLUP_MAX_DAYS)  # a daily type's list window is longer
            end = add_days(day, step) if add_days(day, step) < to_day else to_day
            # Ojas change: roll up the Fitbit wearable's data only (the account also holds Apple Health data).
            req = json.dumps({'range': {'start': _civil_date(day), 'end': _civil_date(end)},
                              'dataSourceFamily': WEARABLES_FAMILY})
            body = self.request(f'{API}/{type_id}/dataPoints:dailyRollUp', f'{type_id} dailyRollUp', req)
            archive_page(self.db, self.user_id, type_id, local_midnight(day, self.tz), local_midnight(end, self.tz),
                         body, self._fetched_at())
            out.extend(self._read_page(body, 'rollupDataPoints', f'{type_id} dailyRollUp')[0])
            day = end
        return out
