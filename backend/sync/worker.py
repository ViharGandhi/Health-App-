"""The sync worker: every 15 minutes it walks the users with something to sync, a few at a time, so one person's
backfill can't flood Google's per-project quota for everyone. Per user: pull, then recompute. A Postgres advisory
lock per user keeps two processes (a second replica, a dev server beside a probe) off the same user.

Ported from pulse src/server/worker.ts (https://github.com/adityaongit/pulse, PolyForm Noncommercial 1.0.0).
Pulse runs one async loop; here the loop is a daemon thread and each user's run takes a pooled connection in
autocommit mode (each chunk transaction commits on its own) that also holds the user's advisory lock.

Ojas changes: `recompute` is heart-rate compaction, plus dropping today's recomputed Strain after a change, for now
(pulse's scoring pipeline, push notifications and demo seed source are not ported; our Recovery/Strain still
compute per request). A run whose pull changed data sets `last_changed_at`, so pages know to reload. The worker is
off unless SYNC_WORKER is on (default), DATABASE_URL and the Google client id/secret are set.
"""
from __future__ import annotations

import logging
import os
import threading
import time as _time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from typing import Callable, Optional

from sync.oauth import Google, GoogleError

log = logging.getLogger('ojas.sync')

INTERVAL_MS = 15 * 60_000
# Raw heart rate is kept this many days before compaction to per-minute means (sync re-lists sessions 30 days back).
RAW_HR_DAYS = 30
# Users synced at once in a scheduled cycle. Each user's client paces its own requests, so N users make at most
# N x 4 requests a second against Google's project quota.
CYCLE_CONCURRENCY = 4
FRESH_MS = 5 * 60_000
# At most one live heart-rate pull per user this often, however many tabs poll.
LIVE_MS = 60_000
# The advisory lock's first key: "Pulse" in ASCII, so it can't collide with another app's locks on the database.
LOCK_KEY = 0x50756C73


def _now_ms() -> float:
    return _time.time() * 1000


@dataclass
class UserState:
    running: bool = False
    last_run_at: Optional[float] = None
    last_success_at: Optional[float] = None
    last_error: Optional[str] = None
    # Ojas: the end of the last run whose pull changed stored data (pages refresh when it moves).
    last_changed_at: Optional[float] = None
    # A run queued behind the current one; `again_pull`: that run pulls from the source too.
    again: bool = False
    again_pull: bool = False
    # The last live heart-rate pull's start; `live`: set when that pull ends. `live_stopped`: a 429 or a lost
    # grant, cleared by the next full run.
    live_at: Optional[float] = None
    live: Optional[threading.Event] = None
    live_stopped: bool = False


def _safe(err: BaseException) -> str:
    """A run's error for state and logs: a GoogleError's safe message, else only the exception type (a database
    error's message can quote row values)."""
    return err.message if isinstance(err, GoogleError) else type(err).__name__


def _no_lock(user_id: int, fn: Callable) -> bool:
    fn(None)
    return True


class Worker:
    """A sync loop over users. A user's runs never overlap, a failed run never stops the loop, and a cycle runs a
    few users at a time. request_sync() runs one user now, outside the cycle.

    `source.pull(db, user_id) -> {'changed': bool}`; optional `source.pull_heart_rate(db, user_id)`.
    `recompute(db, user_id, changed)`. `lock(user_id, fn) -> bool` runs `fn(db)` holding the user's lock, False
    (fn not run) when another process holds it. Optional `after(user_id, changed)` runs once the lock (and its
    connection) is released, still inside the user's run; it must not raise.
    """

    def __init__(self, name: str, source, recompute: Callable, users: Callable[[], list[int]],
                 lock: Callable[[int, Callable], bool] = _no_lock, interval_ms: float = INTERVAL_MS,
                 clock: Callable[[], float] = _now_ms, log_: logging.Logger = log,
                 stop_event: Optional[threading.Event] = None, after: Optional[Callable[[int, bool], None]] = None):
        self.name, self.source, self.recompute, self.users, self.lock = name, source, recompute, users, lock
        self.after = after
        self.interval_ms, self.clock, self.log = interval_ms, clock, log_
        self._states: dict[int, UserState] = {}
        self._mutex = threading.RLock()
        self._started = False
        self._stop = stop_event or threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._executor = ThreadPoolExecutor(max_workers=CYCLE_CONCURRENCY + 2, thread_name_prefix='ojas-sync')

    def state(self, user_id: int) -> UserState:
        with self._mutex:
            return self._states.setdefault(user_id, UserState())

    def _claim(self, user_id: int) -> bool:
        with self._mutex:
            s = self.state(user_id)
            if s.running:
                return False
            s.running = True
            return True

    def _run_claimed(self, user_id: int, pull: bool = True) -> None:
        """One run for a user already marked running; `pull` False: recompute from what is stored."""
        s = self.state(user_id)
        live = s.live
        if live is not None:
            live.wait()  # a live pull holds the lock for a second; let it finish rather than skip the run
        try:
            pulled = {'changed': False}

            def body(db):
                pulled['changed'] = self.source.pull(db, user_id)['changed'] if pull else False
                self.recompute(db, user_id, pulled['changed'])
            got = self.lock(user_id, body)
            if got:
                s.last_success_at = self.clock()
                s.last_error = None
                if pulled['changed']:
                    s.last_changed_at = s.last_success_at
                if self.after is not None:
                    self.after(user_id, pulled['changed'])
        except Exception as err:  # noqa: BLE001 - a failed run never stops the loop
            s.last_error = _safe(err)
            self.log.error(f'[worker] user {user_id} run failed: {s.last_error}')
        finally:
            with self._mutex:
                s.last_run_at = self.clock()
                s.running = False
                s.live_stopped = False
                again, again_pull = s.again, s.again_pull
                s.again = s.again_pull = False
                if again:
                    s.running = True
        if again:
            self._run_claimed(user_id, again_pull)

    def cycle(self) -> None:
        try:
            queue = deque(u for u in self.users() if not self.state(u).running)

            def drain():
                while True:
                    with self._mutex:
                        if not queue:
                            return
                        user_id = queue.popleft()
                    if self._claim(user_id):
                        self._run_claimed(user_id)
            futures = [self._executor.submit(drain) for _ in range(CYCLE_CONCURRENCY)]
            for f in futures:
                f.result()
        except Exception as err:  # noqa: BLE001
            self.log.error(f'[worker] listing users failed: {_safe(err)}')

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.cycle()
            self._stop.wait(self.interval_ms / 1000)

    def start(self) -> None:
        with self._mutex:
            if self._started:
                return
            self._started = True
        self.log.info(f'[worker] started (source: {self.name})')
        self._thread = threading.Thread(target=self._loop, name='ojas-sync-loop', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def request_sync(self, user_id: int, force: bool = False, pull: bool = True) -> Optional[Future]:
        """Runs the user now unless their run is in progress or their last one finished under 5 minutes ago.
        Gated on the last finished run, not the last success, so a failing source isn't retried on every page load.
        `force` (a new Google grant, "Sync now") skips that gate, and mid-run queues one more run right after.
        `pull` False recomputes the stored data without a source pull. Returns the started run, if any."""
        with self._mutex:
            if not self._started:
                return None
            s = self.state(user_id)
            if s.running:
                if force:
                    s.again = True
                    s.again_pull = s.again_pull or pull
                return None
            if not force and s.last_run_at is not None and self.clock() - s.last_run_at < FRESH_MS:
                return None
            s.running = True
        return self._executor.submit(self._run_claimed, user_id, pull)

    def pull_heart_rate(self, user_id: int) -> None:
        """The live heart-rate pull, returned when it is done or skipped: skipped while the user's full run is going
        (or another process holds their lock), within LIVE_MS of the last one, and after a 429 or a lost grant until
        the next full run. Never raises: the caller shows what is stored either way."""
        pull = getattr(self.source, 'pull_heart_rate', None)
        with self._mutex:
            s = self.state(user_id)
            if (pull is None or s.running or s.live_stopped
                    or (s.live_at is not None and self.clock() - s.live_at < LIVE_MS)):
                return
            s.live_at = self.clock()
            done = s.live = threading.Event()
        try:
            self.lock(user_id, lambda db: pull(db, user_id))
        except Exception as err:  # noqa: BLE001
            if isinstance(err, GoogleError) and (err.status == 429 or err.code in ('auth_revoked', 'not_connected')):
                s.live_stopped = True
            self.log.error(f'[worker] user {user_id} live heart rate failed: {_safe(err)}')
        finally:
            s.live = None
            done.set()

    def is_running(self, user_id: int) -> bool:
        with self._mutex:
            s = self._states.get(user_id)
            return s.running if s else False

    def state_of(self, user_id: int) -> dict:
        s = self.state(user_id)
        return {'running': s.running, 'last_run_at': s.last_run_at, 'last_success_at': s.last_success_at,
                'last_error': s.last_error, 'last_changed_at': s.last_changed_at}


def with_user_lock(conn, user_id: int, fn: Callable) -> bool:
    """Runs `fn(conn)` holding a session advisory lock on (LOCK_KEY, user_id); False (fn not run) when it is taken.
    A session lock lives on one connection, so the same connection does the work and the release."""
    got = conn.execute('SELECT pg_try_advisory_lock(%s::int, %s::int)', (LOCK_KEY, user_id)).fetchone()[0]
    if not got:
        return False
    try:
        fn(conn)
    finally:
        conn.execute('SELECT pg_advisory_unlock(%s::int, %s::int)', (LOCK_KEY, user_id))
    return True


# --- The process-wide worker (Ojas wiring of pulse's startWorker) -------------------------------------

_worker: Optional[Worker] = None
_worker_lock = threading.Lock()


def flag_on() -> bool:
    return os.getenv('SYNC_WORKER', '1').strip().lower() not in ('0', 'false', 'no', 'off', '')


def google_config() -> Optional[Google]:
    cid, secret = os.getenv('GOOGLE_CLIENT_ID', ''), os.getenv('GOOGLE_CLIENT_SECRET', '')
    return Google(cid, secret) if cid and secret else None


def enabled() -> bool:
    """SYNC_WORKER on (default), Google client id and secret set, and DATABASE_URL configured. Off in tests."""
    if not flag_on() or google_config() is None:
        return False
    from pg.db import database_url
    try:
        database_url()
    except RuntimeError:
        return False
    return True


def user_time_zone(db, user_id: int) -> str:
    """The zone the user's days are in: the profile version in force today, else users.time_zone, else UTC."""
    from zoneinfo import ZoneInfo
    row = db.execute(
        'SELECT COALESCE((SELECT time_zone FROM user_profile_versions WHERE user_id = %s AND effective_from <= current_date '
        'ORDER BY effective_from DESC LIMIT 1), (SELECT time_zone FROM users WHERE user_id = %s))',
        (user_id, user_id)).fetchone()
    name = row[0] if row else None
    try:
        ZoneInfo(name)
        return name
    except (TypeError, ValueError, KeyError, OSError):
        return 'UTC'


class _AppSource:
    """The app's source: one GoogleSource per pull, windows in the user's zone."""

    def __init__(self, google: Google, cancel: threading.Event):
        self.google, self.cancel = google, cancel

    def _source(self, db, user_id: int, http):
        from sync.sync import GoogleSource
        return GoogleSource(self.google, user_time_zone(db, user_id), http=http, cancel=self.cancel)

    def pull(self, db, user_id: int) -> dict:
        import httpx
        try:
            with httpx.Client() as http:  # one connection pool per run, closed after it
                return self._source(db, user_id, http).pull(db, user_id)
        except GoogleError as err:
            if err.code in ('auth_revoked', 'invalid_grant'):  # pulse notifySyncProblem (Phase 6 web push)
                import feature_jobs
                feature_jobs.notify_sync_problem(db, user_id)
            raise

    def pull_heart_rate(self, db, user_id: int) -> None:
        import httpx
        with httpx.Client() as http:
            self._source(db, user_id, http).pull_heart_rate(db, user_id)


def _recompute(db, user_id: int, changed: bool) -> None:
    """pulse: recomputeIfNeeded, compactHr, notifications. Here compaction, and after a change today's recomputed
    Strain is dropped so the next read uses the new data (see the module note)."""
    from sync.samples import bucket_of, compact_hr
    with db.transaction():
        compact_hr(db, user_id, bucket_of(_time.time()) - RAW_HR_DAYS, user_time_zone(db, user_id))
    if changed:
        import pulse_days
        from strain_days import forget_recent
        forget_recent(user_id)
        pulse_days.forget_recent(user_id)


def _after_run(user_id: int, changed: bool) -> None:
    """Phase 6 (feature_jobs.py): outcomes and reports, then the day's notifications. Runs after the user's lock is
    released so it never holds a second pooled connection; never raises."""
    import feature_jobs
    feature_jobs.after_run(user_id, changed)


def _pooled_lock(user_id: int, fn: Callable) -> bool:
    from pg.db import pool
    with pool().connection() as conn:
        conn.autocommit = True
        try:
            return with_user_lock(conn, user_id, fn)
        finally:
            with suppress(Exception):
                conn.autocommit = False


def _grantees() -> list[int]:
    """Everyone with a live grant. A revoked one waits for the user to reconnect."""
    from pg.db import pool
    with pool().connection() as conn:
        return [r[0] for r in conn.execute('SELECT user_id FROM oauth_tokens WHERE revoked_at IS NULL ORDER BY user_id')]


def start_worker() -> Optional[Worker]:
    """Starts the process-wide worker once, after applying pending migrations. None when sync is not enabled."""
    global _worker
    with _worker_lock:
        if _worker is not None:
            return _worker
        if not enabled():
            log.info('[worker] sync worker off (SYNC_WORKER, DATABASE_URL or Google credentials not set)')
            return None
        from pg import migrate
        from pg.db import database_url
        migrate.apply(database_url())
        stop = threading.Event()  # set by stop(): a pull in progress ends at its next Google request
        _worker = Worker('google', _AppSource(google_config(), stop), _recompute, _grantees, lock=_pooled_lock,
                         stop_event=stop, after=_after_run)
        _worker.start()
        return _worker


def stop_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is not None:
            _worker.stop()
            _worker = None


def current() -> Optional[Worker]:
    return _worker


def request_sync(user_id: int, force: bool = False, pull: bool = True) -> None:
    """Fire-and-forget, so a visit doesn't wait for the next scheduled run. Nothing without a worker."""
    if _worker is not None:
        _worker.request_sync(user_id, force=force, pull=pull)


def pull_heart_rate(user_id: int) -> None:
    """The live heart-rate view's throttled pull; nothing without a worker."""
    if _worker is not None:
        _worker.pull_heart_rate(user_id)


def sync_and_wait(user_id: int, timeout_ms: float = 60_000, worker: Optional[Worker] = None,
                  sleep: Callable[[float], None] = _time.sleep) -> dict:
    """"Sync now": a forced run for the user, returned when it has finished (a run already going finishes first,
    then the forced one). Gives up waiting after `timeout_ms`; the run itself carries on."""
    w = worker or _worker
    if w is None:
        return {'ok': False, 'error': 'The sync worker isn’t running'}
    runs = 2 if w.is_running(user_id) else 1
    seen = w.state_of(user_id)['last_run_at']
    changed_before = w.state_of(user_id)['last_changed_at']
    w.request_sync(user_id, force=True)
    end = w.clock() + timeout_ms
    while runs > 0 and w.clock() < end:
        sleep(0.2)
        now = w.state_of(user_id)['last_run_at']
        if now != seen:
            seen = now
            runs -= 1
    if runs > 0:
        return {'ok': True, 'error': None, 'changed': False}  # still going: the status updates when it lands
    state = w.state_of(user_id)
    return {'ok': state['last_error'] is None, 'error': state['last_error'],
            'changed': state['last_changed_at'] != changed_before}
