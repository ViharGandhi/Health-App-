"""pg/import_sqlite.py on small synthetic SQLite files: one account only, verbatim, idempotent."""
import hashlib
import json
import sqlite3

import pytest

psycopg = pytest.importorskip('psycopg')

from pg import import_sqlite  # noqa: E402

OLD, CURRENT = '1001', '2002'
STRAIN = '{"strain": 12.5, "zones": [1, 2], "day": {"_date": "2026-11-20"}, "start": {"_datetime": "2026-11-20T00:00:00+01:00"}}'


def identity(provider_user_id):
    return hashlib.sha256(f'account:{provider_user_id}'.encode()).hexdigest()


def build(tmp_path, *, profile_users=(2,)):
    health = sqlite3.connect(tmp_path / 'health.sqlite3')
    health.executescript('''
        CREATE TABLE users (user_id INTEGER PRIMARY KEY, timezone TEXT NOT NULL);
        CREATE TABLE provider_accounts (provider_account_id INTEGER PRIMARY KEY, user_id INTEGER, provider TEXT,
            provider_user_id TEXT, connected_at INTEGER);
        CREATE TABLE user_profile_versions (user_id INTEGER, effective_from_date TEXT, birth_date TEXT, age_years INTEGER,
            sex TEXT, timezone TEXT, max_hr_override_bpm INTEGER, created_at INTEGER);
        CREATE TABLE user_effort_ratings (user_id INTEGER, activity_id TEXT, activity_date TEXT, rpe INTEGER,
            minutes REAL, updated_at TEXT);
        CREATE TABLE user_morning_checkins (user_id INTEGER, checkin_date TEXT, feeling INTEGER, updated_at TEXT);
        CREATE TABLE daily_strain_results (user_id INTEGER);
    ''')
    health.executemany('INSERT INTO users VALUES (?,?)', [(1, 'UTC'), (2, 'Europe/Berlin')])
    health.executemany("INSERT INTO provider_accounts VALUES (?,?,'google_health',?,?)",
                       [(1, 1, OLD, 1_700_000_000), (2, 2, CURRENT, 1_700_000_100)])
    for user in profile_users:
        health.execute("INSERT INTO user_profile_versions VALUES (?, '2026-11-01', '1990-01-0' || ?, NULL, 'unknown', "
                       "'Europe/Berlin', NULL, 1700000000)", (user, user))
    for user in (1, 2):
        health.execute("INSERT INTO user_effort_ratings VALUES (?, 'act-' || ?, '2026-11-20', 7, 45.0, '2026-11-20 18:00:00')", (user, user))
        health.execute("INSERT INTO user_morning_checkins VALUES (?, '2026-11-21', 4, '2026-11-21 07:00:00')", (user,))
    health.commit()

    cache = sqlite3.connect(tmp_path / 'health_cache.sqlite3')
    cache.executescript('''
        CREATE TABLE health_account_aliases (identity_key TEXT PRIMARY KEY, account TEXT NOT NULL);
        CREATE TABLE calculated_days (account TEXT, key TEXT, version INTEGER, expires REAL, payload TEXT);
        CREATE TABLE sleep_rhr (account TEXT, day TEXT, sleep_id TEXT, completed REAL, payload TEXT);
        CREATE TABLE sleep_days (account TEXT, day TEXT, sleep_id TEXT, completed REAL);
        CREATE TABLE awake_heart_rate (account TEXT, day TEXT, timezone TEXT, payload TEXT);
        CREATE TABLE dynamic_steps (account TEXT, day TEXT, count INTEGER);
        CREATE TABLE home_visits (account TEXT PRIMARY KEY, visited REAL);
    ''')
    # The current account reads a legacy partition through an alias; the old one does not.
    accounts = {OLD: identity(OLD), CURRENT: 'legacy-partition'}
    cache.execute('INSERT INTO health_account_aliases VALUES (?,?)', (identity(CURRENT), 'legacy-partition'))
    cache.execute('INSERT INTO home_visits VALUES (?,?)', (accounts[CURRENT], 1_800_000_000))
    cache.execute('INSERT INTO home_visits VALUES (?,?)', (accounts[OLD], 1_750_000_000))
    for account in accounts.values():
        completed = 1_800_000_000.5 if account == accounts[CURRENT] else 1_600_000_000.0
        cache.execute('INSERT INTO calculated_days VALUES (?, ?, 7, 253402300799, ?)',
                      (account, 'finalized-strain:abc123:2026-11-20', STRAIN))
        cache.execute('INSERT INTO calculated_days VALUES (?, ?, 7, 1, ?)', (account, 'abc123:2026-11-21', '{}'))
        cache.execute("INSERT INTO sleep_rhr VALUES (?, '2026-11-21', 'users/x/sleep/1', ?, ?)",
                      (account, completed, '{"method": "ASLEEP_TIME_WEIGHTED_V1", "value": 51.25}'))
        cache.execute("INSERT INTO sleep_days VALUES (?, '2026-11-21', 's', ?)", (account, completed))
        cache.execute("INSERT INTO awake_heart_rate VALUES (?, '2026-11-20', 'Europe/Berlin', '{\"value\": 70}')", (account,))
        cache.executemany('INSERT INTO dynamic_steps VALUES (?,?,?)', [(account, '2026-11-20', 9000), (account, '2026-11-21', 100)])
    cache.commit()
    return health, cache


@pytest.fixture
def sqlite_files(tmp_path):
    health, cache = build(tmp_path)
    yield health, cache
    health.close()
    cache.close()


def test_imports_only_the_current_account_verbatim_and_idempotently(pg, sqlite_files):
    health, cache = sqlite_files
    selection, counts = import_sqlite.run(pg, health, cache, apply=True)
    assert selection['sqlite_user_id'] == 2 and selection['cache_account'] == 'legacy-partition'
    assert counts == {'users': (1, 1), 'user_profile_versions': (1, 1), 'effort_ratings': (1, 1),
                      'morning_checkins': (1, 1), 'strain_days': (1, 1), 'sleep_rhr': (1, 1),
                      'awake_heart_rate': (1, 1), 'daily_metrics.steps': (2, 2)}
    users = pg.execute('SELECT user_id, google_health_user_id, time_zone FROM users').fetchall()
    assert [(identity_, zone) for _, identity_, zone in users] == [(CURRENT, 'Europe/Berlin')]
    user = users[0][0]
    assert pg.execute('SELECT activity_id FROM effort_ratings WHERE user_id = %s', (user,)).fetchall() == [('act-2',)]
    assert pg.execute('SELECT birth_date::text FROM user_profile_versions').fetchall() == [('1990-01-02',)]
    result, params, finalized = pg.execute('SELECT result, params, finalized FROM strain_days').fetchone()
    assert result == json.loads(STRAIN) and finalized
    assert params == {'source': 'health_cache.sqlite3 calculated_days', 'strain_profile': 'abc123', 'calculation_version': 7}
    assert pg.execute('SELECT method, payload FROM sleep_rhr').fetchone() == (
        'ASLEEP_TIME_WEIGHTED_V1', {'method': 'ASLEEP_TIME_WEIGHTED_V1', 'value': 51.25})
    assert pg.execute('SELECT day::text, steps FROM daily_metrics ORDER BY day').fetchall() == [
        ('2026-11-20', 9000), ('2026-11-21', 100)]
    assert import_sqlite.not_migrated(health, cache, selection) == {
        'sleep_days (cache)': 1, 'daily_strain_results (health)': 0}

    _, again = import_sqlite.run(pg, health, cache, apply=True)
    assert all(inserted == 0 for _, inserted in again.values())


def test_dry_run_writes_nothing(pg, sqlite_files):
    health, cache = sqlite_files
    _, counts = import_sqlite.run(pg, health, cache, apply=False)
    assert counts['daily_metrics.steps'] == (2, 2)
    assert pg.execute('SELECT count(*) FROM users').fetchone()[0] == 0


def test_selection_signals_must_agree(pg, tmp_path):
    health, cache = build(tmp_path, profile_users=(1,))
    try:
        with pytest.raises(import_sqlite.SelectionError):
            import_sqlite.select_account(health, cache)
        with pytest.raises(import_sqlite.SelectionError):
            import_sqlite.select_account(health, cache, birth_date='1990-01-01')
        assert import_sqlite.select_account(health, cache, sqlite_user_id=1)['sqlite_user_id'] == 1
    finally:
        health.close()
        cache.close()


def test_birth_date_signal(sqlite_files):
    health, cache = sqlite_files
    assert import_sqlite.select_account(health, cache, birth_date='1990-01-02')['sqlite_user_id'] == 2
    with pytest.raises(import_sqlite.SelectionError):
        import_sqlite.select_account(health, cache, birth_date='1999-09-09')
