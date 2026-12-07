"""Weekly (ISO week) and monthly reports on Postgres (reports, 0006). The model is pulse_features.build_report
(pulse src/core/algorithms/reports.ts); the read model follows pulse src/server/queries/reports.ts.

Rules (pulse upserts every period on every run; Ojas stores each once):
- A period is stored once it has ended (its last day is before today) and every one of its days from the first
  outcome day on is a finalized outcome_days row; it is never recomputed. In-progress periods are not shown.
- The report's top behaviour effects are journal impact as of the period's last day, frozen with it.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import outcome_days
import pulse_features as pf

VERSION = 'reports-v1'

BALANCE = {
    'LOAD_SWEET_SPOT': ('balanced', 'Balanced', 'Your strain matched your recovery most days.'),
    'LOAD_BUILDING_FAST': ('overreaching', 'Overreaching', 'Your load rose faster than your body is used to. Watch your Recovery.'),
    'LOAD_SPIKING': ('overreaching', 'Overreaching', 'Your load jumped well above your usual. Injury and illness risk rise.'),
    'LOAD_RAMPING_DOWN': ('undertrained', 'Undertrained', 'Your load dropped below your usual. Fitness slowly fades if this lasts.'),
}


def read_reports(conn, user_id: int) -> dict[str, dict]:
    return {p: d for p, d in conn.execute('SELECT period, data FROM reports WHERE user_id = %s', (user_id,)).fetchall()}


def finalize_ready(conn, user_id: int, today: date, outcomes: dict) -> dict[str, dict]:
    """Stores every ended, fully final period not stored yet; returns all stored reports."""
    import journal_store
    stored = read_reports(conn, user_id)
    if not outcomes:
        return stored
    first = min(outcomes)
    rows = outcome_days.report_rows(outcomes)
    impact_rows = outcome_days.impact_outcomes(outcomes)
    entries = None
    new = {}
    for period in pf.report_periods(rows):
        start, end = pf.period_bounds(period)
        if period in stored or end >= today:
            continue
        days = [max(start, first) + timedelta(days=i) for i in range((end - max(start, first)).days + 1)]
        if not all(d in outcomes and outcomes[d].finalized for d in days):
            continue
        if entries is None:
            entries = journal_store.entries(conn, user_id, first - timedelta(days=journal_store.WINDOW_DAYS), today)
        impacts = pf.journal_impact([e for e in entries if e['day'] < end + timedelta(days=1)],
                                    [o for o in impact_rows if o['day'] <= end], end) if entries else []
        new[period] = pf.build_report(period, rows, impacts)
    if new:
        with conn.transaction():
            for period, data in new.items():
                conn.execute('INSERT INTO reports (user_id, period, kind, data, params) VALUES (%s, %s, %s, %s::jsonb, '
                             '%s::jsonb) ON CONFLICT (user_id, period) DO NOTHING',
                             (user_id, period, data['kind'], json.dumps(data, allow_nan=False),
                              json.dumps({'version': VERSION})))
        stored = read_reports(conn, user_id)
    return stored


def archive(reports: dict[str, dict]) -> dict:
    """pulse getReportArchive: every stored week and month with data, newest first."""
    out = {'weeks': [], 'months': []}
    for period in sorted(reports, reverse=True):
        r = reports[period]
        if not r['days']:
            continue
        a = r['averages']
        (out['weeks'] if r['kind'] == 'week' else out['months']).append({
            'period': period, 'start': r['start'], 'end': r['end'], 'partial': r['partial'],
            'recovery': a['recovery'], 'strain': a['strain'], 'sleep_perf': a['sleep_perf']})
    return out


def _insight(r: dict, word: str) -> str | None:
    """pulse insightOf (without the strain-target clause: Ojas has no Strain Target)."""
    if r['averages']['recovery'] is None:
        return None
    b = r['bands']
    scored = b['green'] + b['yellow'] + b['red']
    mood = 'A demanding' if b['red'] > b['green'] else 'A strong' if b['green'] * 2 >= scored else 'A balanced'
    parts = [f"{mood} {word}: {b['green']} green {'day' if b['green'] == 1 else 'days'}."]
    d = r['deltas']['sleep_perf']
    if d is not None and abs(d) >= 3:
        parts.append(f"Hours vs. needed {'rose' if d > 0 else 'dipped'} {abs(pf.js_round(d)):.0f} points from last {word}.")
    return ' '.join(parts)


def view(reports: dict[str, dict], period: str, strain_of: dict | None = None) -> dict | None:
    """pulse getReport: one stored period with its neighbours, key stats against the previous period, bands,
    training balance, top behaviour effects and the best and worst day. None for a period without data."""
    import journal_store
    r = reports.get(period)
    if not r or not r['days']:
        return None
    kind = r['kind']
    same = sorted(p for p, x in reports.items() if x['kind'] == kind and x['days'])
    i = same.index(period)
    prev = reports[same[i - 1]] if i > 0 else None
    a, pa = r['averages'], (prev or {}).get('averages') or {}

    def stat(key, label, value, previous, unit, direction):
        return {'key': key, 'label': label, 'value': value, 'unit': unit, 'average': previous, 'direction': direction}
    tb = r['training_balance']
    balance = BALANCE.get(tb['status']) if tb else None
    scored = sum(r['bands'].values())
    strain_of = strain_of or {}
    return {
        'period': period, 'kind': kind, 'start': r['start'], 'end': r['end'], 'partial': r['partial'],
        'prev': same[i - 1] if i > 0 else None, 'next': same[i + 1] if i + 1 < len(same) else None,
        'dials': [{'key': 'sleep', 'label': 'Avg hours vs. needed', 'value': a['sleep_perf'], 'delta': r['deltas']['sleep_perf']},
                  {'key': 'recovery', 'label': 'Avg recovery', 'value': a['recovery'], 'delta': r['deltas']['recovery']},
                  {'key': 'strain', 'label': 'Avg strain', 'value': a['strain'], 'delta': r['deltas']['strain']}],
        'insight': _insight(r, kind),
        'bands': r['bands'] if scored else None,
        'averages': [
            stat('recovery', 'Recovery', a['recovery'], pa.get('recovery'), '%', 'up'),
            stat('strain', 'Day strain', a['strain'], pa.get('strain'), None, 'neutral'),
            stat('sleep_perf', 'Hours vs. needed', a['sleep_perf'], pa.get('sleep_perf'), '%', 'up'),
            stat('sleep_hours', 'Hours of sleep', a['sleep_hours'], pa.get('sleep_hours'), 'h', 'up'),
            stat('consistency', 'Sleep consistency', r['sleep_consistency'], (prev or {}).get('sleep_consistency'), '%', 'up'),
            stat('hrv', 'Heart rate variability', a['hrv'], pa.get('hrv'), 'ms', 'up'),
            stat('rhr', 'Resting heart rate', a['rhr'], pa.get('rhr'), 'bpm', 'down'),
        ],
        'training_balance': None if not balance else {'status': balance[0], 'word': balance[1], 'acwr': tb['acwr'],
                                                      'line': balance[2]},
        'top_impacts': [{'key': t['tag'], 'label': journal_store.label_of(t['tag']),
                         'delta': t['effects']['recovery']['delta'], 'effect': t['effects']['recovery']['label'],
                         'yes': t['effects']['recovery']['n_yes'], 'no': t['effects']['recovery']['n_no'],
                         'ci': [t['effects']['recovery']['ci_low'], t['effects']['recovery']['ci_high']]}
                        for t in r['top_impacts']],
        'best_worst': None if not (r['best'] and r['worst'] and scored >= 2) else [
            {'label': 'Best day', **r['best'], 'strain': strain_of.get(r['best']['day'])},
            {'label': 'Worst day', **r['worst'], 'strain': strain_of.get(r['worst']['day'])}],
    }
