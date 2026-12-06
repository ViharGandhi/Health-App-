"""Band heart rate and per-minute steps, one row per user and UTC day (hr_days, steps_days).

Ported from pulse src/server/samples.ts (https://github.com/adityaongit/pulse, PolyForm
Noncommercial 1.0.0): parallel arrays of second-of-day offsets and values, sorted by offset. UTC
buckets never move when the time zone changes.

Ojas changes: `bucket` is the UTC day as a date (0001), and hr_days keeps a third parallel array,
`utc_offset_min`, so a heart-rate value here is a `(bpm, utc_offset_min)` pair. Compaction skips any
day whose Strain is not finalized yet (scoring-input-inventory.md: past Strain is computed from raw
heart rate before it is compacted).
"""
from __future__ import annotations

from typing import Optional

from sync.time import bucket_date, date_bucket, js_round

DAY = 86_400
TABLES = {'hr': 'hr_days', 'steps': 'steps_days'}


def bucket_of(ts: float) -> int:
    return int(ts // DAY)


def _load(db, table: str, user_id: int, lo: int, hi: int) -> list[tuple[int, list[int], list]]:
    """Rows of buckets touching [lo, hi): (bucket, offsets, values), values as (bpm, offset) pairs for hr."""
    if hi <= lo:
        return []
    if table == 'hr':
        rows = db.execute('SELECT bucket, offsets, "values", utc_offset_min FROM hr_days '
                          'WHERE user_id = %s AND bucket BETWEEN %s AND %s ORDER BY bucket',
                          (user_id, bucket_date(bucket_of(lo)), bucket_date(bucket_of(hi - 1)))).fetchall()
        return [(date_bucket(b), list(o), list(zip(v, u))) for b, o, v, u in rows]
    rows = db.execute('SELECT bucket, offsets, "values" FROM steps_days '
                      'WHERE user_id = %s AND bucket BETWEEN %s AND %s ORDER BY bucket',
                      (user_id, bucket_date(bucket_of(lo)), bucket_date(bucket_of(hi - 1)))).fetchall()
    return [(date_bucket(b), list(o), list(v)) for b, o, v in rows]


def read_samples(db, table: str, user_id: int, lo: int, hi: int) -> list[tuple[int, object]]:
    """Samples with lo <= ts < hi, in time order: (ts, value)."""
    out = []
    for bucket, offsets, values in _load(db, table, user_id, lo, hi):
        base = bucket * DAY
        for off, v in zip(offsets, values):
            ts = base + off
            if lo <= ts < hi:
                out.append((ts, v))
    return out


def read_hr(db, user_id: int, lo: int, hi: int) -> list[dict]:
    """Heart rate as the scorers want it (with each sample's UTC offset in minutes)."""
    return [{'ts': ts, 'bpm': v[0], 'utc_offset_min': v[1]} for ts, v in read_samples(db, 'hr', user_id, lo, hi)]


def sample_range(db, table: str, user_id: int) -> Optional[dict]:
    """The first and last sample time, or None with none. Reads only the first and last bucket's end offsets."""
    t = TABLES[table]
    row = db.execute(
        f"SELECT (SELECT (bucket - date '1970-01-01') * 86400 + offsets[1] FROM {t} WHERE user_id = %s "
        f"ORDER BY bucket LIMIT 1), (SELECT (bucket - date '1970-01-01') * 86400 + offsets[array_length(offsets, 1)] "
        f"FROM {t} WHERE user_id = %s ORDER BY bucket DESC LIMIT 1)", (user_id, user_id)).fetchone()
    return None if row is None or row[0] is None or row[1] is None else {'min': int(row[0]), 'max': int(row[1])}


def merge_samples(db, table: str, user_id: int, win_start: int, win_end: int, incoming: dict, mode: str) -> list[int]:
    """Merges a sync window's samples into storage and returns the timestamps whose value changed (added, updated
    or removed), for dirty-day marking.
    - "replace" (heart rate): inside [start, end) the stored samples become exactly `incoming`; outside, they stay.
    - "max" (steps): each minute keeps the larger of stored and incoming; nothing is removed.
    """
    lo, hi = win_start, win_end
    for k in incoming:
        if k < lo:
            lo = k
        if k + 1 > hi:
            hi = k + 1
    stored = {b: (o, v) for b, o, v in _load(db, table, user_id, lo, hi)}
    buckets = set(stored)
    for ts in incoming:
        buckets.add(bucket_of(ts))
    if mode == 'replace':
        buckets.update(range(bucket_of(win_start), bucket_of(win_end - 1) + 1))

    changed: list[int] = []
    for b in sorted(buckets):
        base = b * DAY
        before: dict[int, object] = {}
        if b in stored:
            for off, v in zip(*stored[b]):
                before[base + off] = v
        after = dict(before)
        if mode == 'replace':
            for ts in before:
                if win_start <= ts < win_end and ts not in incoming:
                    del after[ts]
        for ts, v in incoming.items():
            if bucket_of(ts) != b:
                continue
            if mode == 'max':
                prev = before.get(ts, v)
                after[ts] = max(v, prev)
            else:
                after[ts] = v
        n = len(changed)
        for ts in sorted(set(before) | set(after)):
            if before.get(ts) != after.get(ts):
                changed.append(ts)
        if len(changed) == n:
            continue
        ordered = sorted(after.items())
        if not ordered:
            db.execute(f'DELETE FROM {TABLES[table]} WHERE user_id = %s AND bucket = %s', (user_id, bucket_date(b)))
            continue
        offsets = [ts - base for ts, _ in ordered]
        if table == 'hr':
            db.execute(
                'INSERT INTO hr_days (user_id, bucket, offsets, "values", utc_offset_min, minute) '
                'VALUES (%s, %s, %s, %s, %s, false) ON CONFLICT (user_id, bucket) DO UPDATE SET '
                'offsets = excluded.offsets, "values" = excluded."values", utc_offset_min = excluded.utc_offset_min, '
                'minute = false',
                (user_id, bucket_date(b), offsets, [v[0] for _, v in ordered], [v[1] for _, v in ordered]))
        else:
            db.execute(
                'INSERT INTO steps_days (user_id, bucket, offsets, "values") VALUES (%s, %s, %s, %s) '
                'ON CONFLICT (user_id, bucket) DO UPDATE SET offsets = excluded.offsets, "values" = excluded."values"',
                (user_id, bucket_date(b), offsets, [v for _, v in ordered]))
    return changed


# Buckets compacted per call: the first pass over a long history is spread across runs, each short under the user's lock.
COMPACT_BATCH = 30


def compact_hr(db, user_id: int, before_bucket: int, time_zone: str = 'UTC') -> int:
    """Compacts raw heart-rate days before `before_bucket` to one rounded mean per minute (offset = the minute's
    first second), oldest first, at most COMPACT_BATCH rows. Returns the number of rows compacted.

    Ojas addition: a UTC day is compacted only when every local day it touches (in `time_zone`) has a finalized
    strain_days row; a missing row counts as not finalized. Each minute keeps its first sample's UTC offset."""
    rows = db.execute(
        """SELECT h.bucket, h.offsets, h."values", h.utc_offset_min FROM hr_days h
           WHERE h.user_id = %(user)s AND NOT h.minute AND h.bucket < %(before)s
             AND NOT EXISTS (
               SELECT 1 FROM (VALUES
                   (((h.bucket::timestamp AT TIME ZONE 'UTC') AT TIME ZONE %(tz)s)::date),
                   ((((h.bucket + 1)::timestamp AT TIME ZONE 'UTC' - interval '1 second') AT TIME ZONE %(tz)s)::date)
               ) AS touched(day)
               WHERE NOT EXISTS (SELECT 1 FROM strain_days s
                                 WHERE s.user_id = h.user_id AND s.day = touched.day AND s.finalized))
           ORDER BY h.bucket LIMIT %(limit)s""",
        {'user': user_id, 'before': bucket_date(before_bucket), 'tz': time_zone, 'limit': COMPACT_BATCH}).fetchall()
    for bucket, offsets, values, utc_offsets in rows:
        minutes: dict[int, list] = {}
        for off, v, u in zip(offsets, values, utc_offsets):
            a = minutes.setdefault(off // 60, [0, 0, u])
            a[0] += v
            a[1] += 1
        ordered = sorted(minutes.items())
        db.execute(
            'UPDATE hr_days SET offsets = %s, "values" = %s, utc_offset_min = %s, minute = true '
            'WHERE user_id = %s AND bucket = %s',
            ([m * 60 for m, _ in ordered], [js_round(s / n) for _, (s, n, _) in ordered], [u for _, (_, _, u) in ordered],
             user_id, bucket))
    return len(rows)
