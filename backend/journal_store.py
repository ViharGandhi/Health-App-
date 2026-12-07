"""The daily behaviour journal on Postgres (journal_entries, journal_impacts; 0006).

Ported from pulse src/server/actions/journal.ts (saveJournalEntry), src/server/queries/journal.ts (getJournal,
getJournalInsights) and the impact step of src/server/pipeline/stage2.ts. Ojas keeps pulse's nine default
behaviours (pulse_features.DEFAULT_BEHAVIOURS); custom behaviours, the catalogue picker, follow-up details and the
free-text note are not ported. Impact is the slow part (a 1000-resample bootstrap per behaviour and metric), so it
is cached per user under a hash of its inputs, as pulse memoises it on its inputs.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Optional

import pulse_features as pf

WINDOW_DAYS = pf.IMPACT_WINDOW_DAYS


def save_entry(conn, user_id: int, day: date, tag: str, value: Optional[bool]) -> None:
    """Upserts (or with value None deletes) one answer. ValueError for an unknown behaviour."""
    if tag not in pf.BEHAVIOUR_LABELS:
        raise ValueError(f'Unknown behaviour: {tag}')
    if value is None:
        conn.execute('DELETE FROM journal_entries WHERE user_id = %s AND day = %s AND tag = %s', (user_id, day, tag))
    else:
        conn.execute('INSERT INTO journal_entries (user_id, day, tag, value) VALUES (%s, %s, %s, %s) '
                     'ON CONFLICT (user_id, day, tag) DO UPDATE SET value = excluded.value, updated_at = now()',
                     (user_id, day, tag, int(bool(value))))


def entries(conn, user_id: int, start: date, end: date) -> list[dict]:
    """pulse JournalDay rows (oldest first) for days with at least one answer."""
    by_day: dict[date, dict] = {}
    for day, tag, value in conn.execute('SELECT day, tag, value FROM journal_entries WHERE user_id = %s '
                                        'AND day >= %s AND day <= %s ORDER BY day, tag', (user_id, start, end)):
        by_day.setdefault(day, {})[tag] = bool(value)
    return [{'day': d, 'tags': tags} for d, tags in sorted(by_day.items())]


def _key(window_entries: list[dict], window_outcomes: list[dict]) -> str:
    def plain(rows):
        return [{k: (v.isoformat() if isinstance(v, date) else v) for k, v in r.items()} for r in rows]
    return hashlib.sha256(json.dumps([plain(window_entries), plain(window_outcomes)], sort_keys=True).encode()).hexdigest()


def impact(conn, user_id: int, as_of: date, outcomes: list[dict], all_entries: Optional[list[dict]] = None) -> list[dict]:
    """journal_impact as of `as_of`, from the cache when its inputs are unchanged (only the latest is cached)."""
    start = as_of - timedelta(days=WINDOW_DAYS)
    if all_entries is None:
        all_entries = entries(conn, user_id, start, as_of - timedelta(days=1))
    window_entries = [e for e in all_entries if start <= e['day'] < as_of]
    window_outcomes = [o for o in outcomes if start < o['day'] <= as_of]
    key = _key(window_entries, window_outcomes)
    row = conn.execute('SELECT as_of, input_key, impacts FROM journal_impacts WHERE user_id = %s', (user_id,)).fetchone()
    if row and row[0] == as_of and row[1] == key:
        return row[2]
    result = pf.journal_impact(window_entries, window_outcomes, as_of)
    conn.execute('INSERT INTO journal_impacts (user_id, as_of, input_key, impacts) VALUES (%s, %s, %s, %s::jsonb) '
                 'ON CONFLICT (user_id) DO UPDATE SET as_of = excluded.as_of, input_key = excluded.input_key, '
                 'impacts = excluded.impacts, computed_at = now() WHERE journal_impacts.as_of <= excluded.as_of',
                 (user_id, as_of, key, json.dumps(result, allow_nan=False)))
    return result


def label_of(tag: str) -> str:
    return pf.BEHAVIOUR_LABELS.get(tag, tag.replace('_', ' ').capitalize())


def insights(impacts: list[dict], metric: str = 'recovery') -> dict:
    """pulse getJournalInsights: items with an estimate (largest |delta| first) and behaviours that need more days."""
    items, needs_more = [], []
    for t in impacts:
        e = t['effects'][metric]
        name = label_of(t['tag'])
        if e['label'] == 'not_enough_data' or e['delta'] is None:
            needs_more.append({'key': t['tag'], 'label': name, 'yes': e['n_yes'], 'no': e['n_no']})
            continue
        items.append({'key': t['tag'], 'label': name, 'delta': e['delta'],
                      'effect': 'positive' if e['label'] == 'positive' else 'negative' if e['label'] == 'negative' else 'none',
                      'yes': e['n_yes'], 'no': e['n_no'], 'ci': [e['ci_low'], e['ci_high']]})
    items.sort(key=lambda i: (-abs(i['delta']), i['key']))
    return {'metric': metric, 'unit': 'SD' if metric == 'hrv_z' else '%', 'items': items, 'needs_more': needs_more}


def teaser(impacts: list[dict]) -> dict:
    """pulse getJournal teaser: the strongest clear Recovery effect so far."""
    strongest = next((t for t in impacts if t['effects']['recovery']['label'] in ('positive', 'negative')), None)
    if not strongest:
        return {'ready': False, 'text': 'Insights appear after 5 days with and 5 without a behaviour.'}
    delta = strongest['effects']['recovery']['delta']
    return {'ready': True, 'text': f"Your strongest effect so far: {label_of(strongest['tag']).lower()} "
                                   f"{'lowers' if delta < 0 else 'raises'} next-day Recovery by "
                                   f'{abs(pf.js_round(delta)):.0f}%.'}


def journal_day(conn, user_id: int, day: date, today: date) -> dict:
    """pulse getJournal for `day`: the behaviours, the day's answers and a 30-day strip of answered days."""
    return journal_view(entries(conn, user_id, min(day, today - timedelta(days=29)), today), day, today)


def journal_view(rows: list[dict], day: date, today: date) -> dict:
    """journal_day from entry rows (also the demo's)."""
    strip_start = min(day, today - timedelta(days=29))
    answered = {r['day']: r['tags'] for r in rows if strip_start <= r['day'] <= today}
    strip = [{'day': (strip_start + timedelta(days=i)).isoformat(), 'done': strip_start + timedelta(days=i) in answered}
             for i in range((today - strip_start).days + 1)]
    mine = answered.get(day, {})
    history = [{'day': d.isoformat(), 'yes': [label_of(t) for t, v in tags.items() if v]}
               for d, tags in sorted(answered.items(), reverse=True) if d >= today - timedelta(days=29)]
    return {'day': day.isoformat(), 'today': today.isoformat(), 'behaviours': list(pf.DEFAULT_BEHAVIOURS),
            'entries': mine, 'done': bool(mine), 'strip': strip, 'history': history}
