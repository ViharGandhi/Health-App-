"""One-off copy of what cannot be re-downloaded from the old SQLite files into Postgres.

Reads backend/data/health.sqlite3 and health_cache.sqlite3 read-only and copies,
for ONE account only: profile versions, effort ratings, morning check-ins,
finalized Strain days, sleep RHR, awake heart rate and daily steps. Everything
else is re-downloadable and comes back through sync.

Dry-run by default: the inserts run and are rolled back, so the counts include
real conflicts. --apply commits. Re-running is safe (ON CONFLICT DO NOTHING).
Prints table names and row counts only, never health values or identifiers.

Run from backend/ after `python -m pg.migrate`:
    python -m pg.import_sqlite [--apply] [--birth-date YYYY-MM-DD] [--sqlite-user-id N]

The account is the one with the most recent activity. It must also be the only
account with a profile version (or with --birth-date, the only one with that
birth date); if the signals disagree the script stops unless --sqlite-user-id is given.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

DATA_DIR = Path(__file__).resolve().parent.parent / 'data'
FINALIZED_PREFIX = 'finalized-strain:'
TABLES = ('users', 'user_profile_versions', 'effort_ratings', 'morning_checkins', 'strain_days',
          'sleep_rhr', 'awake_heart_rate', 'daily_metrics.steps')


class SelectionError(Exception):
    pass


def open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(f'{path.name} not found in {path.parent}')
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def _has_table(conn, name) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _rows(conn, table, sql, params=()):
    return conn.execute(sql, params).fetchall() if _has_table(conn, table) else []


def cache_account(cache, provider_user_id: str) -> str:
    """The health_cache.sqlite3 partition key, as google_health_client derives it."""
    identity = hashlib.sha256(f'account:{provider_user_id}'.encode()).hexdigest()
    row = _rows(cache, 'health_account_aliases', 'SELECT account FROM health_account_aliases WHERE identity_key=?', (identity,))
    return row[0][0] if row else identity


def _last_activity(health, cache, connected_at, account) -> float:
    stamps = [connected_at or 0]
    for table, column in (('home_visits', 'visited'), ('dynamic_state', 'completed'),
                          ('sleep_days', 'completed'), ('sleep_rhr', 'completed')):
        stamps += [r[0] for r in _rows(cache, table, f'SELECT MAX({column}) FROM {table} WHERE account=?', (account,)) if r[0]]
    return max(stamps)


def select_account(health, cache, *, birth_date=None, sqlite_user_id=None) -> dict:
    accounts = {}
    for user_id, provider_user_id, connected_at in health.execute(
            "SELECT user_id, provider_user_id, connected_at FROM provider_accounts WHERE provider='google_health'"):
        account = cache_account(cache, provider_user_id)
        accounts[user_id] = {'sqlite_user_id': user_id, 'provider_user_id': provider_user_id, 'cache_account': account,
                             'last_activity': _last_activity(health, cache, connected_at, account)}
    if not accounts:
        raise SelectionError('No Google account in health.sqlite3')
    if sqlite_user_id is not None:
        if sqlite_user_id not in accounts:
            raise SelectionError(f'SQLite user {sqlite_user_id} has no Google account')
        return {**accounts[sqlite_user_id], 'reason': 'chosen with --sqlite-user-id'}
    latest = max(accounts.values(), key=lambda a: a['last_activity'])['sqlite_user_id']
    if birth_date:
        profiled = {r[0] for r in health.execute('SELECT DISTINCT user_id FROM user_profile_versions WHERE birth_date=?', (birth_date,))}
        signal = 'the given birth date'
    else:
        profiled = {r[0] for r in health.execute('SELECT DISTINCT user_id FROM user_profile_versions')}
        signal = 'a profile version'
    if profiled != {latest}:
        raise SelectionError(f'Signals disagree: most recent activity is SQLite user {latest}, users with {signal}: '
                             f'{sorted(profiled)}. Re-run with --sqlite-user-id.')
    return {**accounts[latest], 'reason': f'most recent activity and the only account with {signal}'}


def _utc_text(value):
    """SQLite CURRENT_TIMESTAMP text is naive UTC."""
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc) if value else None


def _insert(pg, sql, rows) -> int:
    inserted = 0
    for row in rows:
        inserted += pg.execute(sql, row).rowcount
    return inserted


def import_account(pg, health, cache, selection) -> dict:
    """Copy the selected account's irreplaceable rows. Returns {table: (read, inserted)}."""
    sqlite_user, account = selection['sqlite_user_id'], selection['cache_account']
    counts = {}
    zone = health.execute('SELECT timezone FROM users WHERE user_id=?', (sqlite_user,)).fetchone()
    inserted = pg.execute('INSERT INTO users (google_health_user_id, time_zone) VALUES (%s, %s) '
                          'ON CONFLICT (google_health_user_id) DO NOTHING',
                          (selection['provider_user_id'], zone[0] if zone else 'UTC')).rowcount
    counts['users'] = (1, inserted)
    user = pg.execute('SELECT user_id FROM users WHERE google_health_user_id = %s',
                      (selection['provider_user_id'],)).fetchone()[0]

    rows = health.execute('SELECT effective_from_date, birth_date, age_years, sex, timezone, max_hr_override_bpm, created_at '
                          'FROM user_profile_versions WHERE user_id=? ORDER BY effective_from_date', (sqlite_user,)).fetchall()
    counts['user_profile_versions'] = (len(rows), _insert(pg,
        'INSERT INTO user_profile_versions (user_id, effective_from, birth_date, age_years, sex, time_zone, max_hr, created_at) '
        'VALUES (%s, %s, %s, %s, %s, %s, %s, to_timestamp(%s)) ON CONFLICT (user_id, effective_from) DO NOTHING',
        [(user, *row) for row in rows]))

    # TODO(Phase 2): activity_id is still the legacy local-time hash; re-key to
    # Google's exercise data point name once exercises are synced into Postgres.
    rows = _rows(health, 'user_effort_ratings', 'SELECT activity_id, activity_date, rpe, minutes, updated_at '
                 'FROM user_effort_ratings WHERE user_id=?', (sqlite_user,))
    counts['effort_ratings'] = (len(rows), _insert(pg,
        'INSERT INTO effort_ratings (user_id, activity_id, activity_date, rpe, minutes, updated_at) '
        'VALUES (%s, %s, %s, %s, %s, COALESCE(%s, now())) ON CONFLICT (user_id, activity_id) DO NOTHING',
        [(user, a, d, rpe, minutes, _utc_text(stamp)) for a, d, rpe, minutes, stamp in rows]))

    rows = _rows(health, 'user_morning_checkins', 'SELECT checkin_date, feeling, updated_at '
                 'FROM user_morning_checkins WHERE user_id=?', (sqlite_user,))
    counts['morning_checkins'] = (len(rows), _insert(pg,
        'INSERT INTO morning_checkins (user_id, checkin_date, feeling, updated_at) '
        'VALUES (%s, %s, %s, COALESCE(%s, now())) ON CONFLICT (user_id, checkin_date) DO NOTHING',
        [(user, d, feeling, _utc_text(stamp)) for d, feeling, stamp in rows]))

    # Key: finalized-strain:<strain_profile hash>:<day>. The hash cannot be
    # reversed into age/sex/time zone/config, so params records the hash itself.
    rows = _rows(cache, 'calculated_days', 'SELECT key, version, payload FROM calculated_days '
                 'WHERE account=? AND key LIKE ?', (account, FINALIZED_PREFIX + '%'))
    strain = []
    for key, version, payload in rows:
        profile, day = key[len(FINALIZED_PREFIX):].rsplit(':', 1)
        params = {'source': 'health_cache.sqlite3 calculated_days', 'strain_profile': profile, 'calculation_version': version}
        strain.append((user, day, payload, json.dumps(params)))
    counts['strain_days'] = (len(rows), _insert(pg,
        'INSERT INTO strain_days (user_id, day, result, params, finalized) VALUES (%s, %s, %s::jsonb, %s::jsonb, true) '
        'ON CONFLICT (user_id, day) DO NOTHING', strain))

    rows = _rows(cache, 'sleep_rhr', 'SELECT day, sleep_id, completed, payload FROM sleep_rhr WHERE account=?', (account,))
    counts['sleep_rhr'] = (len(rows), _insert(pg,
        'INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) '
        'VALUES (%s, %s, %s, %s, %s::jsonb, to_timestamp(%s)) ON CONFLICT (user_id, day) DO NOTHING',
        [(user, day, sleep_id, json.loads(payload).get('method') or 'unknown', payload, completed)
         for day, sleep_id, completed, payload in rows]))

    rows = _rows(cache, 'awake_heart_rate', 'SELECT day, timezone, payload FROM awake_heart_rate WHERE account=?', (account,))
    counts['awake_heart_rate'] = (len(rows), _insert(pg,
        'INSERT INTO awake_heart_rate (user_id, day, time_zone, payload) VALUES (%s, %s, %s, %s::jsonb) '
        'ON CONFLICT (user_id, day, time_zone) DO NOTHING', [(user, *row) for row in rows]))

    rows = _rows(cache, 'dynamic_steps', 'SELECT day, count FROM dynamic_steps WHERE account=?', (account,))
    counts['daily_metrics.steps'] = (len(rows), _insert(pg,
        'INSERT INTO daily_metrics (user_id, day, steps) VALUES (%s, %s, %s) ON CONFLICT (user_id, day) DO NOTHING',
        [(user, *row) for row in rows]))
    return counts


def not_migrated(health, cache, selection) -> dict:
    """Rows of this account with no Postgres target in Phase 1 (reported, not copied)."""
    return {
        'sleep_days (cache)': len(_rows(cache, 'sleep_days', 'SELECT 1 FROM sleep_days WHERE account=?', (selection['cache_account'],))),
        'daily_strain_results (health)': len(_rows(health, 'daily_strain_results',
                                                   'SELECT 1 FROM daily_strain_results WHERE user_id=?', (selection['sqlite_user_id'],))),
    }


def run(pg, health, cache, *, apply=False, birth_date=None, sqlite_user_id=None):
    selection = select_account(health, cache, birth_date=birth_date, sqlite_user_id=sqlite_user_id)
    with pg.transaction(force_rollback=not apply):
        counts = import_account(pg, health, cache, selection)
    return selection, counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--apply', action='store_true', help='commit (default: dry run, rolled back)')
    parser.add_argument('--birth-date', help='YYYY-MM-DD; the account must be the only one with this birth date')
    parser.add_argument('--sqlite-user-id', type=int, help='override the account selection')
    parser.add_argument('--data-dir', type=Path, default=DATA_DIR)
    args = parser.parse_args(argv)

    import psycopg
    from pg.db import database_url
    health = open_readonly(args.data_dir / 'health.sqlite3')
    cache = open_readonly(args.data_dir / 'health_cache.sqlite3')
    try:
        with psycopg.connect(database_url(), connect_timeout=10) as pg:
            selection, counts = run(pg, health, cache, apply=args.apply, birth_date=args.birth_date,
                                    sqlite_user_id=args.sqlite_user_id)
            database = pg.info.dbname
        leftovers = not_migrated(health, cache, selection)
    except SelectionError as error:
        print(f'Stopped: {error}', file=sys.stderr)
        return 2
    finally:
        health.close()
        cache.close()
    mode = 'APPLIED' if args.apply else 'DRY RUN (rolled back)'
    print(f'{mode} into database {database!r}')
    print(f'Account: SQLite user_id {selection["sqlite_user_id"]} ({selection["reason"]})')
    print(f'{"table":<24} {"read":>6} {"inserted" if args.apply else "would insert":>13}')
    for table in TABLES:
        read, inserted = counts[table]
        print(f'{table:<24} {read:>6} {inserted:>13}')
    for name, count in leftovers.items():
        print(f'not migrated (no Phase 1 table): {name}: {count} rows')
    return 0


if __name__ == '__main__':
    sys.exit(main())
