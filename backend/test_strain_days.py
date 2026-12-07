"""strain_days on Postgres: finalize once, max HR from today on, today recomputed, compaction after finalizing."""
import asyncio
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import pg_source
import strain_days
import strain_service
from main import STRAIN_CONFIG
from pg_source import PostgresHealthClient
from strain_service import load_strain_days
from sync.client import TimeWindow
from sync.map import map_heart_rate
from sync.samples import bucket_of, compact_hr
from sync.sync import Writer, set_state
from sync.time import local_midnight
from sync_testing import TZ, hr_point

ZONE = ZoneInfo(TZ)
DAY = date(2026, 9, 22)
AGE = 30


def lm(day):
    return local_midnight(day.isoformat(), TZ)


def noon(day):
    return datetime.combine(day, time(12), tzinfo=ZONE)


@pytest.fixture
def user(pg, monkeypatch):
    monkeypatch.setattr(pg_source, 'connection_provider', lambda: nullcontext(pg))
    strain_days._recent.clear()
    user = pg.execute("INSERT INTO users (google_health_user_id, time_zone) VALUES ('health-s', %s) RETURNING user_id",
                      (TZ,)).fetchone()[0]
    return user


def client_for(user, **kw):
    client = PostgresHealthClient(user, **kw)
    client.strain_timezone, client.strain_sex, client.strain_sex_defaulted, client.strain_hr_max = ZONE, 'm', False, None
    return client


def heart_rate(pg, user, first, last, bpm=lambda k: 70 + (k % 90)):
    """Samples every 20 s from local midnight of `first` to `last` (a day's local midnight, or an instant)."""
    end = int(last.timestamp()) if isinstance(last, datetime) else lm(last)
    points = [hr_point(ts, bpm(k)) for k, ts in enumerate(range(lm(first), end, 20))]
    Writer(TZ, user).write_hr(pg, map_heart_rate(points, TZ), TimeWindow(lm(first), end))


def cursors(pg, user, through):
    for key in ('heart-rate', 'exercise'):
        set_state(pg, user, key, synced_through=int(through.timestamp()))
    set_state(pg, user, 'sleep-rhr', last_success_at=int(through.timestamp()))


def rows(pg, user):
    return pg.execute('SELECT day, finalized, params FROM strain_days WHERE user_id = %s ORDER BY day', (user,)).fetchall()


def load(client, day, now, age=AGE, start=None):
    return asyncio.run(load_strain_days(client, start or day, day, now, age, STRAIN_CONFIG))


def test_a_past_day_is_finalized_once_with_its_params_and_never_recomputed(pg, user):
    heart_rate(pg, user, DAY, DAY + timedelta(days=2))
    cursors(pg, user, noon(DAY + timedelta(days=1)))
    client = client_for(user)
    values, _ = load(client, DAY, noon(DAY + timedelta(days=1)))
    first = values[DAY]
    assert first['strain'] is not None and first['coverage'] > 0
    [(day, finalized, params)] = rows(pg, user)
    assert (day, finalized) == (DAY, True)
    assert params == {'version': 'strain-v3-midnight', 'age': AGE, 'sex': 'm', 'sex_defaulted': False,
                      'time_zone': TZ, 'hr_max': None, 'config': repr(STRAIN_CONFIG)}
    # New inputs, a new max HR, age, sex and time zone: the finalized day is looked up by (user, day) and kept,
    # without loading any raw input.
    heart_rate(pg, user, DAY, DAY + timedelta(days=1), bpm=lambda k: 150)
    other = client_for(user)
    other.strain_hr_max, other.strain_sex, other.strain_timezone = 190.0, 'f', timezone.utc
    with patch.object(strain_service, 'fetch_strain_inputs', side_effect=AssertionError('recomputed')):
        again, _ = load(other, DAY, noon(DAY + timedelta(days=3)), age=40)
    assert again[DAY] == first and again[DAY]['params']['hr_max'] == 208 - .7 * AGE
    assert rows(pg, user)[0][2]['hr_max'] is None


def test_a_day_is_not_finalized_before_its_inputs_are_stored(pg, user):
    heart_rate(pg, user, DAY, DAY + timedelta(days=1))
    client = client_for(user)
    now = noon(DAY + timedelta(days=1))
    # No sync cursors yet.
    assert load(client, DAY, now)[0][DAY]['coverage'] > 0 and rows(pg, user) == []
    # Cursors past the day, but no sample after its end: the band may not have uploaded the evening yet.
    cursors(pg, user, now)
    strain_days._recent.clear()
    load(client, DAY, now)
    assert rows(pg, user) == []
    # A sample after midnight arrives: finalizable once the 60 s in-process value has lapsed.
    heart_rate(pg, user, DAY + timedelta(days=1), DAY + timedelta(days=2))
    load(client, DAY, now)
    assert rows(pg, user) == []
    strain_days._recent.clear()
    load(client, DAY, now)
    assert [r[:2] for r in rows(pg, user)] == [(DAY, True)]


def test_an_unworn_or_compacted_day_is_never_finalized_and_persist_off_writes_nothing(pg, user):
    later = DAY + timedelta(days=5)
    heart_rate(pg, user, later, later + timedelta(days=2))
    cursors(pg, user, noon(later + timedelta(days=1)))
    client = client_for(user)
    values, _ = load(client, later, noon(later + timedelta(days=1)), start=DAY)
    assert values[DAY]['coverage'] == 0
    assert [r[0] for r in rows(pg, user)] == [later]  # no fabricated zero for the unworn days
    pg.execute('DELETE FROM strain_days WHERE user_id = %s', (user,))
    # Persist off (the parity script): computed, never written.
    load(client_for(user, persist_strain=False), later, noon(later + timedelta(days=2)))
    assert rows(pg, user) == []
    # Heart rate compacted to minutes is never finalized from.
    pg.execute('UPDATE hr_days SET minute = true WHERE user_id = %s', (user,))
    load(client, later, noon(later + timedelta(days=2)))
    assert rows(pg, user) == []


def test_max_hr_applies_from_today_and_today_is_recomputed_on_read(pg, user):
    heart_rate(pg, user, DAY, noon(DAY + timedelta(days=1)) + timedelta(hours=1))
    cursors(pg, user, noon(DAY + timedelta(days=1)))
    today = DAY + timedelta(days=1)
    client = client_for(user)
    client.strain_hr_max = 185.0
    values, _ = load(client, today, noon(today), start=DAY)
    # Yesterday finalized (it used the max HR current at the time); today is never written.
    assert [r[:2] for r in rows(pg, user)] == [(DAY, True)]
    assert values[today]['params']['hr_max'] == 185.0
    fetch = strain_service.fetch_strain_inputs
    with patch.object(strain_service, 'fetch_strain_inputs', side_effect=fetch) as spy:
        load(client, today, noon(today) + timedelta(seconds=5), start=DAY)
        assert spy.call_count == 0  # today's short in-process cache
        client.strain_hr_max = 175.0  # a new max HR: today recalculates with it, yesterday keeps its row
        changed, _ = load(client, today, noon(today) + timedelta(seconds=6), start=DAY)
        assert spy.call_count == 1
    assert changed[today]['params']['hr_max'] == 175.0 and changed[DAY] == values[DAY]
    assert rows(pg, user)[0][2]['hr_max'] == 185.0
    # After midnight "today" is a past day: it is not served from today's cache but finalized once stored.
    heart_rate(pg, user, today, noon(today + timedelta(days=1)))
    cursors(pg, user, noon(today + timedelta(days=1)))
    load(client, today + timedelta(days=1), noon(today + timedelta(days=1)), start=DAY)
    assert [r[:2] for r in rows(pg, user)] == [(DAY, True), (today, True)]


def test_compaction_runs_for_a_utc_day_once_every_local_day_it_touches_is_finalized(pg, user):
    first, last = DAY, DAY + timedelta(days=3)
    heart_rate(pg, user, first, last + timedelta(days=2))
    cursors(pg, user, noon(last + timedelta(days=1)))
    client = client_for(user)
    before = bucket_of(lm(last + timedelta(days=1)))
    # Only the first local day finalized: the UTC day it shares with the next one stays raw.
    load(client, first, noon(last + timedelta(days=1)))
    assert compact_hr(pg, user, before, TZ) == 0
    load(client, last, noon(last + timedelta(days=1)), start=first)
    assert [r[0] for r in rows(pg, user)] == [first + timedelta(days=i) for i in range(4)]
    compacted = compact_hr(pg, user, before, TZ)
    assert compacted >= 3
    # A compacted day never feeds a new finalization, and finalized ones are kept as they were.
    kept = asyncio.run(strain_days.load_strain_days(client, first, last, noon(last + timedelta(days=1)), AGE,
                                                    STRAIN_CONFIG))[0]
    assert all(kept[d]['strain'] is not None for d in kept)


def test_only_the_stored_zones_days_are_finalized_and_resting_hr_must_have_run(pg, user):
    heart_rate(pg, user, DAY, DAY + timedelta(days=2))
    now = noon(DAY + timedelta(days=1))
    cursors(pg, user, now)
    # A request without a time-zone header (UTC days) computes, but never finalizes another zone's days.
    utc = client_for(user)
    utc.strain_timezone = timezone.utc
    assert load(utc, DAY, now)[0][DAY]['coverage'] > 0 and rows(pg, user) == []
    # The sleep resting-HR step has not succeeded since the day ended: its RHR may be missing.
    set_state(pg, user, 'sleep-rhr', last_success_at=lm(DAY + timedelta(days=1)) - 60)
    load(client_for(user), DAY, now)
    assert rows(pg, user) == []
    # An alias of the stored zone has the same day boundaries.
    set_state(pg, user, 'sleep-rhr', last_success_at=int(now.timestamp()))
    alias = client_for(user)
    alias.strain_timezone = ZoneInfo('Asia/Calcutta')
    load(alias, DAY, now)
    assert [r[:2] for r in rows(pg, user)] == [(DAY, True)]


def test_missing_days_around_a_finalized_one_are_computed_in_separate_runs(pg, user):
    heart_rate(pg, user, DAY, DAY + timedelta(days=2))
    now = noon(DAY + timedelta(days=1))
    cursors(pg, user, now)
    client = client_for(user)
    load(client, DAY, now)
    assert [r[0] for r in rows(pg, user)] == [DAY]
    strain_days._recent.clear()
    fetch = strain_service.fetch_strain_inputs
    with patch.object(strain_service, 'fetch_strain_inputs', side_effect=fetch) as spy:
        load(client, DAY + timedelta(days=1), now, start=DAY - timedelta(days=2))
    assert [call.args[1:] for call in spy.call_args_list] == [
        (DAY - timedelta(days=2), DAY - timedelta(days=1)), (DAY + timedelta(days=1), DAY + timedelta(days=1))]
