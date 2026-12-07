"""feature_jobs.py (the sync worker's Phase 6 hook) and its wiring into sync/worker.py: Recovery-ready and bedtime
alerts once a day to subscribed users only, the sync-problem alert, reports finalized after a changed run, and a
hook that never fails a run."""
from datetime import date, datetime, timedelta, timezone

import pytest

import feature_jobs
import outcome_days
import pulse_today
import web_push
from outcome_days import Outcome
from sync import worker as worker_mod
from sync.oauth import GoogleError
from test_web_push import FakeHttp, receiver_keys

FCM = 'https://fcm.googleapis.com/fcm/send/job'
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc).timestamp()
TODAY = date(2026, 12, 7)


def new_user(pg, identity='jobs-1'):
    return pg.execute('INSERT INTO users (google_health_user_id, time_zone) VALUES (%s, %s) RETURNING user_id',
                      (identity, 'UTC')).fetchone()[0]


def kinds(pg, user):
    return sorted(k for (k,) in pg.execute('SELECT kind FROM push_log WHERE user_id = %s', (user,)))


def main_sleep(pg, user, day=TODAY):
    end = datetime(day.year, day.month, day.day, 7, tzinfo=timezone.utc)
    pg.execute('INSERT INTO sleep_sessions (user_id, id, day, start_at, end_at, start_offset_min, end_offset_min, '
               'is_main, asleep_min) VALUES (%s, %s, %s, %s, %s, 0, 0, true, 420)',
               (user, f'm{day}', day, end - timedelta(hours=8), end))


@pytest.fixture
def outcomes(monkeypatch):
    rows = {}
    calls = []

    async def load(client, tz, today, now=None):
        calls.append(today)
        return rows
    monkeypatch.setattr(outcome_days, 'load', load)
    return rows, calls


@pytest.fixture
def no_bedtime(monkeypatch):
    async def never(*a):
        return False
    monkeypatch.setattr(feature_jobs, 'bedtime_due', never)


def test_recovery_ready_is_sent_once_when_last_night_is_scored(pg, outcomes, no_bedtime):
    rows, _ = outcomes
    user = new_user(pg)
    web_push.save_subscription(pg, user, FCM, *receiver_keys())
    http = FakeHttp()
    feature_jobs.after_run(user, False, NOW, http)
    assert http.posts == [] and kinds(pg, user) == []  # no sleep, no score yet
    main_sleep(pg, user)
    rows[TODAY] = Outcome(TODAY, recovery=None, hrv=None)
    feature_jobs.after_run(user, False, NOW, http)
    assert http.posts == []                              # sleep but no HRV / Recovery yet
    rows[TODAY] = Outcome(TODAY, recovery=64.0, hrv=51.0)
    feature_jobs.after_run(user, False, NOW, http)
    feature_jobs.after_run(user, True, NOW + 600, http)
    assert len(http.posts) == 1 and kinds(pg, user) == ['recovery']


def test_unsubscribed_users_get_nothing_and_unchanged_runs_do_no_work(pg, outcomes, no_bedtime):
    rows, calls = outcomes
    user = new_user(pg)
    main_sleep(pg, user)
    rows[TODAY] = Outcome(TODAY, recovery=64.0, hrv=51.0)
    feature_jobs.after_run(user, False, NOW, FakeHttp())
    assert calls == [] and kinds(pg, user) == []
    feature_jobs.after_run(user, True, NOW, FakeHttp())  # a changed run still finalizes outcomes and reports
    assert calls == [TODAY] and kinds(pg, user) == []


def test_a_changed_run_stores_finished_reports(pg, outcomes, no_bedtime):
    rows, _ = outcomes
    user = new_user(pg)
    for i in range(1, 15):
        d = TODAY - timedelta(days=i)
        rows[d] = Outcome(d, recovery=60.0, strain=10.0, sleep_perf=90.0, finalized=True)
    feature_jobs.after_run(user, True, NOW)
    periods = [p for (p,) in pg.execute('SELECT period FROM reports WHERE user_id = %s ORDER BY period', (user,))]
    assert periods == ['2026-11', '2026-W48', '2026-W49']  # November from its first outcome day (partial)


def test_bedtime_reminder_window(pg, monkeypatch):
    user = new_user(pg)
    tz = timezone.utc

    async def plan(client, today, tz_, age, config, now=None):
        assert client.persist_strain is False and client.strain_hr_max is None  # nothing finalized by the worker
        return {'state': 'ready', 'plans': [{'share': 1, 'bedtime_min': -60}]}, None, {}
    monkeypatch.setattr(pulse_today, 'load_planner', plan)
    bedtime = datetime(2026, 12, 7, 23, 0, tzinfo=tz).timestamp()  # -60 min from the wake day's midnight

    def due(minutes_before):
        return feature_jobs._loop().run_until_complete(feature_jobs.bedtime_due(user, tz, bedtime - minutes_before * 60))
    assert [due(m) for m in (60, 46, 45, 30, 15, 14, 0)] == [False, False, True, True, True, False, False]


def test_bedtime_is_sent_once_inside_the_window(pg, outcomes, monkeypatch):
    user = new_user(pg)
    web_push.save_subscription(pg, user, FCM, *receiver_keys())

    async def plan(*a, **kw):
        return {'state': 'ready', 'plans': [{'share': 1, 'bedtime_min': -60}]}, None, {}
    monkeypatch.setattr(pulse_today, 'load_planner', plan)
    at = datetime(2026, 12, 7, 22, 30, tzinfo=timezone.utc).timestamp()
    http = FakeHttp()
    feature_jobs.after_run(user, False, at, http)
    feature_jobs.after_run(user, False, at + 300, http)
    assert len(http.posts) == 1 and kinds(pg, user) == ['bedtime']


def test_calibrating_planner_sends_no_bedtime(pg, monkeypatch):
    user = new_user(pg)

    async def plan(*a, **kw):
        return {'state': 'calibrating', 'nights_left': 3}, None, {}
    monkeypatch.setattr(pulse_today, 'load_planner', plan)
    assert feature_jobs._loop().run_until_complete(feature_jobs.bedtime_due(user, timezone.utc, NOW)) is False


def test_sync_problem_alert_once_a_day(pg):
    user = new_user(pg)
    web_push.save_subscription(pg, user, FCM, *receiver_keys())
    http = FakeHttp()
    feature_jobs.notify_sync_problem(pg, user, NOW, http)
    feature_jobs.notify_sync_problem(pg, user, NOW + 60, http)
    assert len(http.posts) == 1 and kinds(pg, user) == ['sync']


def test_the_app_source_alerts_on_a_lost_grant_and_still_fails_the_run(monkeypatch):
    alerts = []
    monkeypatch.setattr(feature_jobs, 'notify_sync_problem', lambda db, user: alerts.append(user))

    class Source:
        def __init__(self, err):
            self.err = err

        def pull(self, db, user_id):
            raise self.err
    source = worker_mod._AppSource(None, None)
    for err in (GoogleError('auth_revoked', 401), GoogleError('http_503', 503)):
        monkeypatch.setattr(source, '_source', lambda db, user, http, err=err: Source(err))
        with pytest.raises(GoogleError):
            source.pull(object(), 7)
    assert alerts == [7]


def test_the_hook_never_raises(monkeypatch):
    async def boom(*a):
        raise RuntimeError('database down')
    monkeypatch.setattr(feature_jobs, '_after_run', boom)
    feature_jobs.after_run(1, True, NOW)


def test_the_worker_calls_after_once_the_lock_is_released():
    events = []

    def lock(user, fn):
        events.append('lock')
        fn(None)
        events.append('unlock')
        return True

    class Source:
        def pull(self, db, user_id):
            return {'changed': True}
    w = worker_mod.Worker('test', Source(), lambda db, u, c: events.append('recompute'), lambda: [], lock=lock,
                          after=lambda u, c: events.append(('after', u, c)))
    try:
        w.start()
        w.request_sync(5).result(5)
    finally:
        w.stop()
    assert events == ['lock', 'recompute', 'unlock', ('after', 5, True)]


def test_the_real_job_runs_on_a_fresh_subscribed_account(pg):
    # Unmocked (and called past after_run's guard, so an error would fail the test): nothing to send yet.
    user = new_user(pg)
    web_push.save_subscription(pg, user, FCM, *receiver_keys())
    main_sleep(pg, user)
    http = FakeHttp()
    feature_jobs._loop().run_until_complete(feature_jobs._after_run(user, True, NOW, http))
    assert http.posts == [] and kinds(pg, user) == []


def test_a_bedtime_after_midnight_belongs_to_the_evening_before(pg, outcomes, monkeypatch):
    user = new_user(pg)
    web_push.save_subscription(pg, user, FCM, *receiver_keys())
    planned_for = []

    async def plan(client, today, tz_, age, config, now=None):
        planned_for.append(today)
        return {'state': 'ready', 'plans': [{'share': 1, 'bedtime_min': 60}]}, None, {}  # 01:00 the next morning
    monkeypatch.setattr(pulse_today, 'load_planner', plan)
    bedtime = datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc).timestamp()

    def due(minutes_before):
        return feature_jobs._loop().run_until_complete(feature_jobs.bedtime_due(user, timezone.utc, bedtime - minutes_before * 60))
    assert [due(m) for m in (50, 40, 30, 20, 10)] == [False, True, True, True, False]  # 00:10-00:50 straddles midnight
    assert set(planned_for) == {TODAY}  # the evening of Dec 7, before and after midnight
    http = FakeHttp()
    feature_jobs.after_run(user, False, bedtime - 40 * 60, http)  # 00:20 on Dec 8
    feature_jobs.after_run(user, False, bedtime - 44 * 60, http)  # 00:16, same evening: not again
    assert len(http.posts) == 1
    assert pg.execute('SELECT day FROM push_log WHERE user_id = %s', (user,)).fetchall() == [(TODAY,)]
