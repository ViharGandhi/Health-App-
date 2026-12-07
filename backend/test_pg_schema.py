"""Postgres schema (backend/pg/migrations): idempotence, CHECKs, write-once sleep RHR, cascades.

Runs against the separate ojas_test database (conftest.py); skipped without a server.
"""
import pytest

psycopg = pytest.importorskip('psycopg')

from pg import migrate  # noqa: E402

EXPECTED_TABLES = {
    'schema_migrations', 'users', 'oauth_tokens', 'user_profile_versions', 'sync_state', 'intraday_dirty',
    'daily_metrics', 'sleep_rhr', 'hrv_samples', 'hr_days', 'sleep_sessions', 'sleep_segments', 'exercises',
    'activity_level_intervals', 'strain_days', 'awake_heart_rate', 'effort_ratings', 'morning_checkins', 'baselines',
    # 0002_sync
    'raw_payloads', 'steps_days', 'daily_values', 'health_records',
    # 0003_results
    'sleep_stage_sessions', 'sleep_stage_results', 'sleep_stress_results', 'sleep_stress_windows',
    # 0004_pulse_days
    'pulse_days', 'pulse_day_minutes',
    # 0005_health_age_and_seed
    'health_age_weeks',
    # 0006_outcomes_journal_reports
    'outcome_days', 'journal_entries', 'journal_impacts', 'reports',
    # 0007_body_profile_and_push
    'user_body_profile', 'push_subscriptions', 'push_log',
}


def new_user(pg, identity='111'):
    return pg.execute('INSERT INTO users (google_health_user_id) VALUES (%s) RETURNING user_id', (identity,)).fetchone()[0]


def rejected(pg, sql, params):
    """True if the statement violates a CHECK; the savepoint keeps the test transaction usable."""
    try:
        with pg.transaction():
            pg.execute(sql, params)
    except psycopg.errors.CheckViolation:
        return True
    return False


def user_tables(pg):
    return [r[0] for r in pg.execute(
        "SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND column_name = 'user_id' AND table_name <> 'users' ORDER BY table_name")]


def test_migrations_apply_twice_idempotently(pg_url, pg):
    # The fixture applied every migration to an empty schema; runs after that apply nothing.
    assert migrate.apply(pg_url) == []
    assert migrate.apply(pg_url) == []
    versions = [r[0] for r in pg.execute('SELECT version FROM schema_migrations ORDER BY version')]
    assert versions == [path.stem for path in migrate.migration_files()]
    tables = {r[0] for r in pg.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert tables == EXPECTED_TABLES
    # The SQL itself is re-runnable, not only skipped by the runner.
    for path in migrate.migration_files():
        pg.execute(path.read_text(encoding='utf-8'))
    after = {r[0] for r in pg.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert after == EXPECTED_TABLES


def test_effort_rating_checks_mirror_user_inputs(pg):
    user = new_user(pg)
    sql = ('INSERT INTO effort_ratings (user_id, activity_id, activity_date, rpe, minutes) '
           'VALUES (%s, %s, %s, %s, %s)')
    for activity, rpe, minutes in (('a', 0, 30), ('b', 11, 30), ('c', 5, 0), ('d', 5, -1), ('e', 5, 600.5)):
        assert rejected(pg, sql, (user, activity, '2026-12-01', rpe, minutes)), (rpe, minutes)
    for activity, rpe, minutes in (('f', 1, 0.5), ('g', 10, 600)):
        assert not rejected(pg, sql, (user, activity, '2026-12-01', rpe, minutes))
    assert pg.execute('SELECT count(*) FROM effort_ratings WHERE user_id = %s', (user,)).fetchone()[0] == 2


def test_morning_checkin_checks_mirror_user_inputs(pg):
    user = new_user(pg)
    sql = 'INSERT INTO morning_checkins (user_id, checkin_date, feeling) VALUES (%s, %s, %s)'
    assert rejected(pg, sql, (user, '2026-12-01', 0))
    assert rejected(pg, sql, (user, '2026-12-02', 6))
    assert not rejected(pg, sql, (user, '2026-12-03', 1))
    assert not rejected(pg, sql, (user, '2026-12-04', 5))


def test_other_checks(pg):
    user = new_user(pg)
    profile = ('INSERT INTO user_profile_versions (user_id, effective_from, birth_date, sex, time_zone, max_hr) '
               'VALUES (%s, %s, %s, %s, %s, %s)')
    assert rejected(pg, profile, (user, '2026-12-01', None, 'm', 'UTC', None))           # sex vocabulary
    assert rejected(pg, profile, (user, '2026-12-01', None, 'male', 'UTC', 119))         # PERSONAL_HR_MAX_RANGE
    assert rejected(pg, profile, (user, '2026-12-01', '2026-12-02', 'male', 'UTC', None))  # born after the version
    assert not rejected(pg, profile, (user, '2026-12-01', '2000-01-01', 'male', 'UTC', 190))
    assert rejected(pg, "INSERT INTO hr_days (user_id, bucket, offsets, values, utc_offset_min) "
                        "VALUES (%s, '2026-12-01', '{1,2}', '{60}', '{0,0}')", (user,))
    assert rejected(pg, "INSERT INTO strain_days (user_id, day, result, params, finalized, finalized_at) "
                        "VALUES (%s, '2026-12-01', '{}', '{}', false, now())", (user,))
    assert rejected(pg, "INSERT INTO baselines (user_id, metric, low, high, source) VALUES (%s, 'hrv', 50, 40, 'manual')", (user,))
    assert rejected(pg, "INSERT INTO baselines (user_id, metric, low, high, source) VALUES (%s, 'hrv', 40, 50, 'fitbit')", (user,))


def test_health_age_week_checks(pg):
    user = new_user(pg)
    sql = ('INSERT INTO health_age_weeks (user_id, week, state, valid_weeks, delta_years, result, params) '
           "VALUES (%s, %s, %s, %s, %s, '{}', '{}')")
    assert rejected(pg, sql, (user, '2026-12-07', 'building', 4, None))   # a Monday, not a Sunday
    assert rejected(pg, sql, (user, '2026-12-06', 'ready', 6, None))      # ready needs Delta
    assert rejected(pg, sql, (user, '2026-12-06', 'building', 4, 1.0))    # building has none
    assert rejected(pg, sql, (user, '2026-12-06', 'done', 4, None))
    assert rejected(pg, sql, (user, '2026-12-06', 'building', 14, None))
    assert not rejected(pg, sql, (user, '2026-12-06', 'ready', 6, -1.5))


def test_phase6_checks(pg):
    user = new_user(pg)
    assert rejected(pg, "INSERT INTO outcome_days (user_id, day, strain, params) VALUES (%s, '2026-12-01', 22, '{}')", (user,))
    assert rejected(pg, "INSERT INTO journal_entries (user_id, day, tag, value) VALUES (%s, '2026-12-01', 'Bad Tag', 1)", (user,))
    assert rejected(pg, "INSERT INTO journal_entries (user_id, day, tag, value) VALUES (%s, '2026-12-01', 'alcohol', 2)", (user,))
    assert rejected(pg, "INSERT INTO reports (user_id, period, kind, data, params) VALUES (%s, '2026-10', 'week', '{}', '{}')", (user,))
    assert rejected(pg, "INSERT INTO user_body_profile (user_id, sex) VALUES (%s, 'other')", (user,))
    assert rejected(pg, "INSERT INTO user_body_profile (user_id, weight_kg) VALUES (%s, 10)", (user,))
    assert rejected(pg, "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth) VALUES (%s, 'http://x', 'k', 'a')", (user,))
    assert rejected(pg, "INSERT INTO push_log (user_id, kind, day) VALUES (%s, 'spam', '2026-12-01')", (user,))


def test_manual_baselines_are_entered_once_per_metric(pg):
    user = new_user(pg)
    sql = "INSERT INTO baselines (user_id, metric, low, high, source) VALUES (%s, %s, 40, 60, %s)"
    pg.execute(sql, (user, 'hrv', 'manual'))
    pg.execute(sql, (user, 'hrv', 'computed'))  # our own computed rows keep their history
    pg.execute(sql, (user, 'hrv', 'computed'))
    with pytest.raises(psycopg.errors.UniqueViolation):
        with pg.transaction():
            pg.execute(sql, (user, 'hrv', 'manual'))


def test_sleep_rhr_is_write_once(pg):
    user = new_user(pg)
    sql = ('INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) '
           'VALUES (%s, %s, %s, %s, %s::jsonb, now()) ON CONFLICT (user_id, day) DO NOTHING')
    first = pg.execute(sql, (user, '2026-12-01', 'sleep/1', 'ASLEEP_TIME_WEIGHTED_V1', '{"value": 50.5}'))
    second = pg.execute(sql, (user, '2026-12-01', 'sleep/2', 'ASLEEP_TIME_WEIGHTED_V1', '{"value": 99}'))
    assert (first.rowcount, second.rowcount) == (1, 0)
    row = pg.execute('SELECT sleep_id, payload FROM sleep_rhr WHERE user_id = %s', (user,)).fetchone()
    assert row == ('sleep/1', {'value': 50.5})


def insert_everything(pg, user):
    """One row in every per-user table."""
    statements = [
        "INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) VALUES (%(u)s, '\\x00', 'k', now())",
        "INSERT INTO user_profile_versions (user_id, effective_from, time_zone) VALUES (%(u)s, '2026-12-01', 'UTC')",
        "INSERT INTO sync_state (user_id, data_type) VALUES (%(u)s, 'sleep')",
        "INSERT INTO intraday_dirty (user_id, day) VALUES (%(u)s, '2026-12-01')",
        "INSERT INTO daily_metrics (user_id, day, steps) VALUES (%(u)s, '2026-12-01', 1)",
        "INSERT INTO sleep_rhr (user_id, day, sleep_id, method, payload, completed_at) VALUES (%(u)s, '2026-12-01', 's', 'm', '{}', now())",
        "INSERT INTO hrv_samples (user_id, ts, rmssd_ms) VALUES (%(u)s, now(), 30)",
        "INSERT INTO hr_days (user_id, bucket, offsets, values, utc_offset_min) VALUES (%(u)s, '2026-12-01', '{1}', '{60}', '{0}')",
        "INSERT INTO sleep_sessions (user_id, id, day, start_at, end_at) VALUES (%(u)s, 's1', '2026-12-01', now(), now() + interval '8 hours')",
        "INSERT INTO sleep_segments (user_id, session_id, start_at, end_at, stage) VALUES (%(u)s, 's1', now(), now() + interval '1 hour', 'light')",
        "INSERT INTO exercises (user_id, id, day, start_at, end_at) VALUES (%(u)s, 'e1', '2026-12-01', now(), now() + interval '1 hour')",
        "INSERT INTO activity_level_intervals (user_id, start_at, end_at, level) VALUES (%(u)s, now(), now() + interval '1 hour', 'light')",
        "INSERT INTO strain_days (user_id, day, result, params, finalized) VALUES (%(u)s, '2026-12-01', '{}', '{}', true)",
        "INSERT INTO awake_heart_rate (user_id, day, time_zone, payload) VALUES (%(u)s, '2026-12-01', 'UTC', '{}')",
        "INSERT INTO effort_ratings (user_id, activity_id, activity_date, rpe, minutes) VALUES (%(u)s, 'a', '2026-12-01', 5, 30)",
        "INSERT INTO morning_checkins (user_id, checkin_date, feeling) VALUES (%(u)s, '2026-12-01', 3)",
        "INSERT INTO baselines (user_id, metric, low, high, source) VALUES (%(u)s, 'hrv', 40, 60, 'manual')",
        # 0002_sync
        "INSERT INTO raw_payloads (user_id, type, range_start, range_end, body_hash, gz_body, fetched_at) "
        "VALUES (%(u)s, 'sleep', now(), now(), 'h', '\\x00', now())",
        "INSERT INTO steps_days (user_id, bucket, offsets, values) VALUES (%(u)s, '2026-12-01', '{60}', '{10}')",
        "INSERT INTO daily_values (user_id, day, key, value) VALUES (%(u)s, '2026-12-01', 'floors', 3)",
        "INSERT INTO health_records (user_id, id, kind, ts, day, data) VALUES (%(u)s, 'r1', 'ecg', now(), '2026-12-01', '{}')",
        # 0003_results
        "INSERT INTO sleep_stage_sessions (user_id, sleep_id, night_date, start_at, end_at, state) "
        "VALUES (%(u)s, 's1', '2026-12-01', now(), now() + interval '8 hours', 'ok')",
        "INSERT INTO sleep_stage_results (user_id, sleep_id, night_date, payload) VALUES (%(u)s, 's1', '2026-12-01', '{}')",
        "INSERT INTO sleep_stress_results (user_id, sleep_id, night_date, computed_at, algo_version, payload) "
        "VALUES (%(u)s, 's1', '2026-12-01', now(), 'v', '{}')",
        "INSERT INTO sleep_stress_windows (user_id, sleep_id, start_at, end_at, stage, ln_hrv, hr, minutes) "
        "VALUES (%(u)s, 's1', now(), now() + interval '5 minutes', 'light', 3.5, 60, 5)",
        "INSERT INTO pulse_days (user_id, day, hr_count, hr_minutes_am, hr_minutes_pm, stress, params) "
        "VALUES (%(u)s, '2026-12-01', 1, 1, 0, '{}', '{}')",
        "INSERT INTO pulse_day_minutes (user_id, day, hr, stress) VALUES (%(u)s, '2026-12-01', '{60}', '{NULL}')",
        # 0005_health_age_and_seed
        "INSERT INTO health_age_weeks (user_id, week, state, valid_weeks, result, params) "
        "VALUES (%(u)s, '2026-12-06', 'building', 4, '{}', '{}')",
        # 0006_outcomes_journal_reports
        "INSERT INTO outcome_days (user_id, day, recovery, params) VALUES (%(u)s, '2026-12-01', 50, '{}')",
        "INSERT INTO journal_entries (user_id, day, tag, value) VALUES (%(u)s, '2026-12-01', 'alcohol', 1)",
        "INSERT INTO journal_impacts (user_id, as_of, input_key, impacts) VALUES (%(u)s, '2026-12-01', 'k', '[]')",
        "INSERT INTO reports (user_id, period, kind, data, params) VALUES (%(u)s, '2026-W48', 'week', '{}', '{}')",
        # 0007_body_profile_and_push
        "INSERT INTO user_body_profile (user_id, sex, weight_kg) VALUES (%(u)s, 'female', 60)",
        "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth) "
        "VALUES (%(u)s, 'https://fcm.googleapis.com/fcm/send/' || %(u)s, 'k', 'a')",
        "INSERT INTO push_log (user_id, kind, day) VALUES (%(u)s, 'recovery', '2026-12-01')",
    ]
    for statement in statements:
        pg.execute(statement, {'u': user})


def counts(pg, user):
    return {table: pg.execute(f'SELECT count(*) FROM {table} WHERE user_id = %s', (user,)).fetchone()[0]
            for table in user_tables(pg)}


def test_deleting_a_user_cascades_to_every_table_and_only_that_user(pg):
    doomed, kept = new_user(pg, '111'), new_user(pg, '222')
    insert_everything(pg, doomed)
    insert_everything(pg, kept)
    assert all(n == 1 for n in counts(pg, doomed).values()), counts(pg, doomed)
    pg.execute('DELETE FROM users WHERE user_id = %s', (doomed,))
    assert all(n == 0 for n in counts(pg, doomed).values())
    assert all(n == 1 for n in counts(pg, kept).values())


def test_every_user_foreign_key_cascades(pg):
    rules = pg.execute(
        "SELECT tc.table_name, rc.delete_rule FROM information_schema.table_constraints tc "
        "JOIN information_schema.referential_constraints rc ON rc.constraint_name = tc.constraint_name "
        "WHERE tc.table_schema = 'public' AND tc.constraint_type = 'FOREIGN KEY'").fetchall()
    assert rules and all(rule == 'CASCADE' for _, rule in rules)
    # Every per-user table is owned through a foreign key.
    assert {table for table, _ in rules} == set(user_tables(pg))


def test_pool_transaction_commits_and_rolls_back(pg_url, monkeypatch):
    from pg import db
    monkeypatch.setenv('DATABASE_URL', pg_url)
    db.close_pool()
    try:
        with db.transaction() as conn:
            conn.execute("INSERT INTO users (google_health_user_id) VALUES ('pool-test')")
        with pytest.raises(RuntimeError):
            with db.transaction() as conn:
                conn.execute("DELETE FROM users WHERE google_health_user_id = 'pool-test'")
                raise RuntimeError('roll back')
        with db.transaction() as conn:
            assert conn.execute("SELECT count(*) FROM users WHERE google_health_user_id = 'pool-test'").fetchone()[0] == 1
            conn.execute("DELETE FROM users WHERE google_health_user_id = 'pool-test'")
    finally:
        db.close_pool()
