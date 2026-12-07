"""Parity gate for migration phase 3: legacy Google reads vs the Postgres source, day by day.

Manual and local only; read-only. Nothing is written anywhere and nothing is saved: the table goes to stdout,
so do not commit its output. Only counts and numeric differences are printed, never health values.

For the signed-in account and each day from --start (2026-11-13) to yesterday, both paths compute the inputs of
recovery_from_history and calculate_strain and the /api/recovery and /api/strain results:
- legacy: GoogleHealthClient reading Google live (`:reconcile` + wearables family; sleep as a plain list), with
  the account's stored legacy credentials, GOOGLE_HEALTH_SESSION_COOKIE, or with --use-postgres-grant the sync
  worker's grant (refreshed in memory only, never stored); our sleep resting HR and the 5-minute HRV window
  counts come, as in production, from the legacy SQLite stores (opened read-only);
- postgres: PostgresHealthClient with strain_days finalization turned off (finalized rows are still read).

Run from the project root:
  .venv/Scripts/python validation/pg_parity.py [--start 2026-11-13] [--age N] [--sex m|f] [--use-postgres-grant]

Expected differences are counted separately rather than hidden: plain list + FITBIT filter vs reconcile +
wearables family, pulse's main-sleep rule (sleep_sessions.is_main) vs ours (main_sleep_key), and the stored wake day
(profile time zone) vs the session's own end offset.
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
sys.path.insert(0, str(ROOT))
os.environ.setdefault('SYNC_WORKER', '0')

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / 'backend' / '.env')

from google_health_client import GoogleHealthClient  # noqa: E402
from health_read_store import clock, point_clock  # noqa: E402
import pg_source  # noqa: E402
from pg_source import PostgresHealthClient, parse_filter  # noqa: E402
from sleep_rhr import saved_rhr_points  # noqa: E402
from sleep_selection import main_sleep_key  # noqa: E402

DATA = ROOT / 'backend' / 'data'
HISTORY_DAYS = 80  # covers the 60-day Recovery baseline window, its exclusions and the 14-day comparison
VITALS = ('hrv', 'rhr', 'respiratory_rate', 'skin_temperature')


# --- Read-only legacy SQLite ----------------------------------------------------------------------

def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn


class ReadOnlyDatabase:
    """The slice of health_database.HealthDatabase that health_normalized_reads uses, opened read-only."""

    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        conn = _ro(self.path)
        try:
            yield conn
        finally:
            conn.close()


def legacy_paths() -> tuple[Path, Path]:
    cache = Path(os.getenv('HEALTH_DATA_DB_PATH', str(DATA / 'health_cache.sqlite3')))
    normalized = Path(os.getenv('HEALTH_DB_PATH', str(DATA / 'health.sqlite3')))
    return cache, (normalized if normalized.is_absolute() else ROOT / 'backend' / normalized)


def legacy_account(cache: Path, identity: str) -> str:
    key = hashlib.sha256(f'account:{identity}'.encode()).hexdigest()
    with _ro(cache) as conn:
        row = conn.execute('SELECT account FROM health_account_aliases WHERE identity_key=?', (key,)).fetchone()
    return row[0] if row else key


def legacy_rhr_points(cache: Path, normalized: Path, account: str, normalized_user, lower: str, upper: str) -> list:
    """GoogleHealthClient._points('daily-resting-heart-rate') on the production legacy path: our sleep RHR."""
    import json
    with _ro(cache) as conn:
        rows = conn.execute('SELECT day,payload FROM sleep_rhr WHERE account=? AND day>=? AND day<=? ORDER BY day',
                            (account, lower[:10], upper[:10])).fetchall()
    points = saved_rhr_points([(day, json.loads(payload)) for day, payload in rows if lower <= clock(day) < upper])
    if not points and normalized_user is not None:
        from health_normalized_reads import resting_hr_points
        from health_read_store import ReadRange
        points = resting_hr_points(ReadOnlyDatabase(normalized), normalized_user, ReadRange('x.date', lower, upper))
    return points


def legacy_credentials(normalized: Path, identity: str, use_grant: bool = False):
    """(SQLite user id, session dict) from the encrypted stored credentials, or the bootstrap cookie."""
    from cryptography.fernet import Fernet
    with _ro(normalized) as conn:
        account = conn.execute("SELECT * FROM provider_accounts WHERE provider='google_health' AND provider_user_id=?",
                               (identity,)).fetchone()
        row = account and conn.execute('SELECT * FROM provider_credentials WHERE provider_account_id=?',
                                       (account['provider_account_id'],)).fetchone()
    user = account['user_id'] if account else None
    key = os.getenv('HEALTH_CREDENTIAL_KEY')
    if row is not None and key:
        if row['key_id'] != hashlib.sha256(key.encode()).hexdigest()[:16]:
            raise SystemExit('HEALTH_CREDENTIAL_KEY does not match the stored credentials')
        cipher = Fernet(key.encode())
        return user, {'health_user_id': identity,
                      'access_token': cipher.decrypt(row['access_token_enc']).decode() if row['access_token_enc'] else '',
                      'refresh_token': cipher.decrypt(row['refresh_token_enc']).decode() if row['refresh_token_enc'] else '',
                      'expires_at': row['access_expires_at']}
    if use_grant:
        grant = postgres_grant(identity)
        if grant:
            return user, grant
    cookie = os.getenv('GOOGLE_HEALTH_SESSION_COOKIE', '')
    if cookie.startswith('soma_session='):
        cookie = cookie.split('=', 1)[1].split(';', 1)[0]
    from auth import _unsign
    session = _unsign(cookie) if cookie else None
    return user, session


def postgres_grant(identity: str):
    """Opt-in (--use-postgres-grant): a session dict from the sync worker's stored grant, read without writing
    (an expired access token is refreshed in memory only, never stored back)."""
    from sync.oauth import _decrypt, _row
    with pg_source.connection() as conn:
        found = conn.execute('SELECT user_id FROM users WHERE google_health_user_id = %s', (identity,)).fetchone()
        row = found and _row(conn, found[0])
    if not row or row[5] is not None:
        return None
    access, refresh, key_id, expires_at = row[0], row[1], row[2], row[3]
    return {'health_user_id': identity, 'access_token': _decrypt(access, key_id) or '',
            'refresh_token': _decrypt(refresh, key_id) or '', 'expires_at': expires_at}


# --- The two clients ---------------------------------------------------------------------------------

class LiveLegacyClient(GoogleHealthClient):
    """GoogleHealthClient reading Google live once per data type over the whole run (heart rate once per local
    day), filtered locally with point_clock as the production SQLite read path does. Writes nothing."""

    def __init__(self, token: str, lower: date, upper: date, rhr):
        super().__init__(token)
        self.window = (lower, upper)
        self.rhr = rhr
        self.lists: dict = {}
        self.hr_days: dict = {}

    async def _points(self, data_type, filter_expr, *, reconcile=True):
        parsed = parse_filter(filter_expr)
        if parsed is None:
            return []
        field, lower, upper = parsed
        if data_type == 'daily-resting-heart-rate':
            return self.rhr(lower or '1900-01-01T00:00:00.000000', upper)
        if data_type == 'heart-rate':
            return await self._heart_rate(field, lower, upper)
        key = (data_type, field, reconcile)
        if key not in self.lists:
            low, high = self.window
            if field.endswith('physical_time'):
                expression = f'{field} >= "{low}T00:00:00Z" AND {field} < "{high}T00:00:00Z"'
            else:
                expression = f'{field} >= "{low}" AND {field} < "{high}"'
            self.lists[key] = await self._fetch_points(data_type, expression, reconcile=reconcile)
        return [p for p in self.lists[key] if (stamp := point_clock(p, field)) is not None
                and (lower is None or lower <= stamp) and stamp < upper]

    async def _heart_rate(self, field, lower, upper):
        first = datetime.fromisoformat(lower).date() - timedelta(days=0 if field.endswith('civil_time') else 1)
        last = datetime.fromisoformat(upper).date() + timedelta(days=0 if field.endswith('civil_time') else 1)
        out = []
        day = first
        while day <= last:
            if day not in self.hr_days:
                points = await self._fetch_points('heart-rate', f'heart_rate.sample_time.civil_time >= "{day}" AND '
                                                  f'heart_rate.sample_time.civil_time < "{day + timedelta(days=1)}"')
                self.hr_days[day] = [(p['heartRate']['sampleTime']['physicalTime'],
                                      p['heartRate']['sampleTime'].get('utcOffset', '0s'), p['heartRate']['beatsPerMinute'])
                                     for p in points if p.get('heartRate', {}).get('sampleTime', {}).get('physicalTime')]
            for physical, offset, bpm in self.hr_days[day]:
                utc = datetime.fromisoformat(physical.replace('Z', '+00:00')).astimezone(timezone.utc).replace(tzinfo=None)
                stamp = (clock((utc + timedelta(seconds=float(offset[:-1]))).isoformat())
                         if field.endswith('civil_time') else clock(physical))
                if lower <= stamp < upper:
                    out.append({'heartRate': {'sampleTime': {'physicalTime': physical, 'utcOffset': offset},
                                              'beatsPerMinute': bpm}})
            day += timedelta(days=1)
        return out


class ParityPostgresClient(PostgresHealthClient):
    """The Postgres source with finalization off; heart rate is read from Postgres once and sliced in memory."""

    def __init__(self, user_id: int):
        super().__init__(user_id, persist_strain=False)
        self.hr = None

    async def _read(self, function, *args):
        if function is pg_source.hr_samples:
            if self.hr is None:
                self.hr = await super()._read(pg_source.hr_samples, 0, 2 ** 31 - 1)
                self.stamps = [ts for ts, _, _ in self.hr]
            low, high = args
            return self.hr[bisect.bisect_left(self.stamps, low):bisect.bisect_left(self.stamps, high)]
        return await super()._read(function, *args)


# --- Comparison -------------------------------------------------------------------------------------

def _max_diff(a: dict, b: dict):
    common = [k for k in a if k in b and a[k] is not None and b[k] is not None]
    return max((abs(float(a[k]) - float(b[k])) for k in common), default=0.0)


def _num(a, b):
    if a is None and b is None:
        return '='
    if a is None or b is None:
        return 'L-' if a is None else 'P-'
    d = abs(float(a) - float(b))
    return '=' if d == 0 else f'{d:.3g}'


def history_cell(legacy: list, postgres: list) -> str:
    a = {p['date']: p['value'] for p in legacy}
    b = {p['date']: p['value'] for p in postgres}
    only = len(set(a) ^ set(b))
    return f'{len(a)}/{len(b)}' + (f' x{only}' if only else '') + f' {_max_diff(a, b):.3g}'


async def inputs_and_outputs(client, day: date, age, windows):
    import main
    from recovery_score import baseline_bounds
    from strain import strain_analytics
    start, _ = baseline_bounds(day)
    history, sleep, need = await asyncio.gather(
        client.get_health_history(start, day, VITALS), client.get_sleep_session(day),
        main._recovery_sleep_need(client, day, age))
    recovery = await main._recovery_response(client, day, history, sleep, need, age, windows)
    strain = await main._compute_real_strain(client, day, age)
    band = strain_analytics([], day, strain.strain, recovery.score, main.STRAIN_CONFIG)['strain_target']
    samples = await client.get_intraday_heart_rate(day, preserve_offset=True)
    workouts = await client.get_workout_sessions(day, preserve_offset=True)
    return {
        'history': history, 'windows': windows,
        'sleep_min': sleep['total_duration'] / 60 if sleep and sleep.get('sleep_duration_available') else None,
        'need_min': need.total_need_min if need else None,
        'hr': (len(samples), samples[0][0] if samples else None, samples[-1][0] if samples else None),
        'workouts': sorted(workouts, key=lambda w: w['start']),
        'recovery': recovery.model_dump(), 'strain': strain.model_dump(), 'target': band,
    }


def row(day, a, b) -> list[str]:
    cells = [day.isoformat()]
    for key in VITALS:
        cells.append(history_cell(a['history'][key], b['history'][key]))
    cells += [_num(a['windows'], b['windows']), _num(a['sleep_min'], b['sleep_min']), _num(a['need_min'], b['need_min'])]
    (na, fa, la), (nb, fb, lb) = a['hr'], b['hr']
    edge = max((abs((x - y).total_seconds()) for x, y in ((fa, fb), (la, lb)) if x and y), default=0)
    cells.append(f'{na}/{nb} {edge:.0f}s')
    wa, wb = a['workouts'], b['workouts']
    wd = max((max(abs((x['start'] - y['start']).total_seconds()), abs((x['end'] - y['end']).total_seconds()),
                  abs(x['active_minutes'] - y['active_minutes']) * 60) for x, y in zip(wa, wb)), default=0)
    cells.append(f'{len(wa)}/{len(wb)} {wd:.0f}s')
    ra, rb = a['recovery'], b['recovery']
    cells += [_num(ra.get('score'), rb.get('score')), '=' if ra.get('status') == rb.get('status') else 'status']
    sa, sb = a['strain'], b['strain']
    cells += [_num(sa.get('strain'), sb.get('strain')), _num(sa.get('coverage'), sb.get('coverage')),
              _num(sa.get('sample_count'), sb.get('sample_count'))]
    ta, tb = a['target'] or {}, b['target'] or {}
    cells.append('=' if ta == tb else 'band')
    return cells


HEADER = ['day', 'hrv n L/P', 'rhr n L/P', 'resp n L/P', 'temp n L/P', 'hrv5m', 'sleep', 'need', 'hr n L/P',
          'workouts', 'recovery', 'rstat', 'strain', 'cover', 'samples', 'target']


def print_table(rows):
    widths = [max(len(r[i]) for r in [HEADER] + rows) for i in range(len(HEADER))]
    for r in [HEADER] + rows:
        print('  '.join(c.ljust(w) for c, w in zip(r, widths)))


async def known_differences(legacy: LiveLegacyClient, postgres: PostgresHealthClient, first: date, last: date):
    """Counts of the expected differences (never values)."""
    from collections import Counter
    sleep = await legacy._points('sleep', f'sleep.interval.civil_end_time >= "{first}" AND '
                                 f'sleep.interval.civil_end_time < "{last + timedelta(days=1)}"', reconcile=False)
    platforms = Counter((p.get('dataSource') or {}).get('platform') or 'none' for p in sleep)
    exercise = await legacy._points('exercise', f'exercise.interval.civil_start_time >= "{first}" AND '
                                    f'exercise.interval.civil_start_time < "{last + timedelta(days=1)}"')
    exercise_platforms = Counter((p.get('dataSource') or {}).get('platform') or 'none' for p in exercise)
    records = await postgres._sleep_records(first, last)
    user_id = postgres.user_id
    ours = {r['date']: r['sleep_id'] for r in records}
    with pg_source.connection() as conn:
        rows = conn.execute('SELECT id, day, is_main, end_at, end_offset_min FROM sleep_sessions WHERE user_id = %s '
                            'AND end_at >= %s AND end_at < %s', (user_id, datetime.combine(first, datetime.min.time(), timezone.utc) - timedelta(days=1),
                                                                 datetime.combine(last, datetime.min.time(), timezone.utc) + timedelta(days=2))).fetchall()
    wake_day_mismatch = sum(1 for _, day, _, end, off in rows
                            if end.astimezone(timezone(timedelta(minutes=off))).date() != day)
    pulse_main = {}
    for sid, _, is_main, end, off in rows:
        if is_main:
            pulse_main[end.astimezone(timezone(timedelta(minutes=off))).date()] = sid
    main_mismatch = sum(1 for d in set(ours) | set(pulse_main) if first <= d <= last and ours.get(d) != pulse_main.get(d))
    print('\nExpected differences (counts only)')
    print(f'  legacy sleep points by platform (plain list, unfiltered): {dict(platforms)}; Postgres keeps FITBIT only')
    print(f'  legacy exercise points by platform (reconcile + wearables): {dict(exercise_platforms)}')
    print(f'  nights where pulse main sleep (is_main; feeds hrv5m and Postgres sleep_rhr) != our main_sleep_key: {main_mismatch}')
    print(f'  sessions whose stored day (profile tz) != wake day by own end offset: {wake_day_mismatch} of {len(rows)}')


async def run(args):
    first = date.fromisoformat(args.start)
    with pg_source.connection() as conn:
        users = conn.execute('SELECT u.user_id, u.google_health_user_id, u.time_zone FROM users u '
                             'JOIN oauth_tokens t USING (user_id) WHERE t.revoked_at IS NULL ORDER BY u.user_id').fetchall()
        if len(users) != 1:
            raise SystemExit(f'Expected one account with a Postgres grant, found {len(users)}')
        user_id, identity, tz_name = users[0]
        profile = conn.execute('SELECT birth_date, sex FROM user_profile_versions WHERE user_id = %s '
                               'ORDER BY effective_from DESC LIMIT 1', (user_id,)).fetchone()
    tz = ZoneInfo(tz_name)
    last = datetime.now(tz).date() - timedelta(days=1)
    age = args.age
    if age is None and profile and profile[0]:
        born = profile[0]
        age = last.year - born.year - ((last.month, last.day) < (born.month, born.day))
    sex = args.sex or ({'male': 'm', 'female': 'f'}.get(profile[1]) if profile else None) or 'm'

    cache, normalized = legacy_paths()
    normalized_user, session = legacy_credentials(normalized, identity, args.use_postgres_grant)
    if not session:
        raise SystemExit('No stored Google credentials or GOOGLE_HEALTH_SESSION_COOKIE: leave the legacy run to the user')
    from auth import get_valid_access_token
    token = await get_valid_access_token(session)  # refreshed in memory only; never saved
    if not token:
        raise SystemExit('Stored Google credentials could not be refreshed')
    account = legacy_account(cache, identity)

    legacy = LiveLegacyClient(token, first - timedelta(days=HISTORY_DAYS), last + timedelta(days=3),
                              lambda lo, hi: legacy_rhr_points(cache, normalized, account, normalized_user, lo, hi))
    postgres = ParityPostgresClient(user_id)
    for client in (legacy, postgres):
        client.strain_timezone, client.strain_sex, client.strain_sex_defaulted, client.strain_hr_max = tz, sex, False, None

    from health_normalized_reads import night_hrv_windows
    rows = []
    day = first
    while day <= last:
        legacy_windows = (night_hrv_windows(ReadOnlyDatabase(normalized), normalized_user, day)
                          if normalized_user is not None else None)
        a = await inputs_and_outputs(legacy, day, age, legacy_windows)
        b = await inputs_and_outputs(postgres, day, age, await postgres.night_hrv_windows(day))
        rows.append(row(day, a, b))
        day += timedelta(days=1)
    print(f'Parity {first}..{last} ({len(rows)} days). L = legacy (Google live), P = Postgres.')
    print('History cells: count L/P, xN = dates on one side only, then the max |difference| on common dates.')
    print('"=" equal, L-/P- missing on that side, else |difference|. hr: samples L/P, max shift of first/last.\n')
    print_table(rows)
    await known_differences(legacy, postgres, first, last)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--start', default='2026-11-13')
    parser.add_argument('--age', type=int)
    parser.add_argument('--sex', choices=('m', 'f'))
    parser.add_argument('--use-postgres-grant', action='store_true',
                        help="use the sync worker's stored Google grant when the legacy store has no credentials")
    asyncio.run(run(parser.parse_args()))


if __name__ == '__main__':
    main()
