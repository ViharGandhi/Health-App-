"""Local-time helpers shared by the sync modules.

Ported from pulse src/server/time.ts (https://github.com/adityaongit/pulse, PolyForm
Noncommercial 1.0.0). Instants are unix seconds; days are local `YYYY-MM-DD` in an IANA
zone. Only the helpers the sync needs are ported (not the age helpers).
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import NamedTuple
from zoneinfo import ZoneInfo

_EPOCH = date(1970, 1, 1)


@lru_cache(maxsize=64)
def _zone(tz: str) -> ZoneInfo:
    return ZoneInfo(tz)


class Wall(NamedTuple):
    day: str
    time: str
    as_utc: int


def wall(s: float, tz: str) -> Wall:
    """Local wall-clock reading of instant `s`: the day, `HH:mm:ss`, and that wall time read as if it were UTC."""
    local = datetime.fromtimestamp(s, _zone(tz))
    return Wall(
        day=f'{local.year:04d}-{local.month:02d}-{local.day:02d}',
        time=f'{local.hour:02d}:{local.minute:02d}:{local.second:02d}',
        as_utc=calendar.timegm((local.year, local.month, local.day, local.hour, local.minute, local.second)),
    )


def local_day(s: float, tz: str) -> str:
    """The local day containing instant `s`."""
    return wall(s, tz).day


def _utc_midnight(day: str) -> int:
    return (date.fromisoformat(day) - _EPOCH).days * 86_400


def add_days(day: str, n: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def days_between(from_day: str, to_day: str) -> int:
    """Whole days from `from_day` to `to_day`."""
    return (date.fromisoformat(to_day) - date.fromisoformat(from_day)).days


def local_midnight(day: str, tz: str) -> int:
    """The first instant of local `day`.

    Midnight is tried under each offset in force within a day of it, and the earliest candidate that
    falls on `day` wins: the first of a repeated midnight (fall-back to 00:00), or the transition itself
    when a spring-forward at 00:00 skips midnight (Santiago, Havana, Azores...).
    """
    utc = _utc_midnight(day)

    def offset(s: int) -> int:
        return wall(s, tz).as_utc - s

    return min(c for c in (utc - offset(utc + d) for d in (-86_400, 0, 86_400)) if local_day(c, tz) == day)


def from_wall(civil: str, tz: str) -> int:
    """The instant a local wall time (`YYYY-MM-DDTHH:mm[:ss]`) names in `tz`; in a DST gap, the same offset trick as local_midnight."""
    text = f'{civil}:00' if len(civil) == 16 else civil
    utc = calendar.timegm(datetime.fromisoformat(text).timetuple())

    def offset(s: int) -> int:
        return wall(s, tz).as_utc - int(s // 1)

    return utc - offset(utc - offset(utc))


def utc_offset_s(s: float, tz: str) -> int:
    """Seconds `tz` is ahead of UTC at instant `s`."""
    return wall(s, tz).as_utc - int(s // 1)


def local_minutes(s: float, tz: str) -> int:
    """Minutes after local midnight of instant `s` (JS Math.round: halves round up)."""
    return js_round((s - local_midnight(local_day(s, tz), tz)) / 60)


def js_round(x: float) -> int:
    """JavaScript's Math.round: the nearest integer, halves toward +infinity (Python's round is banker's)."""
    return int((x + 0.5) // 1)


def iso_utc(s: float) -> str:
    """`new Date(s * 1000).toISOString()`: UTC with milliseconds and a Z."""
    t = datetime.fromtimestamp(s, timezone.utc)
    return t.strftime('%Y-%m-%dT%H:%M:%S.') + f'{t.microsecond // 1000:03d}Z'


# --- Database adapters (Ojas: 0001 stores instants as timestamptz and buckets as date) ---

def to_datetime(s: float | None) -> datetime | None:
    return None if s is None else datetime.fromtimestamp(s, timezone.utc)


def to_unix(t: datetime | None) -> int | None:
    return None if t is None else int(t.timestamp() // 1)


def bucket_date(bucket: int) -> date:
    """hr_days / steps_days bucket (UTC day number) as the date 0001 stores."""
    return _EPOCH + timedelta(days=bucket)


def date_bucket(d: date) -> int:
    return (d - _EPOCH).days
