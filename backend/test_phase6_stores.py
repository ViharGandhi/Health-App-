"""Phase 6 Postgres stores: outcome_days (finalize-once), the journal (answers, the impact cache), reports (stored once
per finished, fully final period) and the optional body profile (never Strain's sex)."""
from datetime import date, timedelta

import pytest

import journal_store
import outcome_days
import pulse_features as pf
import report_store
import user_profile
from outcome_days import Outcome

TODAY = date(2026, 12, 7)  # a Monday


def new_user(pg, identity='p6-1'):
    return pg.execute('INSERT INTO users (google_health_user_id, time_zone) VALUES (%s, %s) RETURNING user_id',
                      (identity, 'UTC')).fetchone()[0]


def outcome(day, finalized=True, **kw):
    base = dict(recovery=60 + day.day % 7, hrv=50.0, hrv_z=0.1, rhr=55.0, strain=10.0 + day.day % 3, sleep_hours=7.4,
                sleep_need_hours=8.0, sleep_perf=92.0, sleep_consistency=80.0)
    return Outcome(day, **{**base, **kw}, finalized=finalized)


def outcomes_between(first, last, unfinal=()):
    out, d = {}, first
    while d <= last:
        out[d] = outcome(d, d not in unfinal)
        d += timedelta(days=1)
    return out


# --- outcome_days ------------------------------------------------------------------------------------------------

def test_outcome_rows_round_trip_and_are_written_once(pg):
    user = new_user(pg)
    day = date(2026, 12, 1)
    outcome_days.finalize(pg, user, [outcome(day)], {'version': outcome_days.VERSION})
    outcome_days.finalize(pg, user, [outcome(day, recovery=1.0)], {'version': outcome_days.VERSION})
    rows = outcome_days.read_rows(pg, user, day, day)
    assert rows[day].finalized and rows[day].recovery == outcome(day).recovery and rows[day].strain == outcome(day).strain


def test_report_rows_carry_acwr_and_impact_rows_the_outcome_metrics():
    outs = outcomes_between(date(2026, 11, 1), date(2026, 11, 30))
    rows = outcome_days.report_rows(outs)
    assert len(rows) == 30 and rows[12]['acwr'] is None and rows[13]['acwr'] is not None  # 14 non-null days
    assert outcome_days.impact_outcomes(outs)[0] == {'day': date(2026, 11, 1), 'recovery': outs[date(2026, 11, 1)].recovery,
                                                     'hrv_z': 0.1, 'sleep_perf': 92.0}


def test_age_comes_from_the_stored_birth_date_only():
    assert outcome_days.age_on(None, TODAY) is None
    assert outcome_days.age_on({'birth_date': '1990-12-08'}, TODAY) == 35
    assert outcome_days.age_on({'birth_date': '2015-01-01'}, TODAY) is None  # adults only


# --- journal -----------------------------------------------------------------------------------------------------

def test_journal_answers_save_clear_and_reject_unknown_behaviours(pg):
    user = new_user(pg)
    journal_store.save_entry(pg, user, date(2026, 12, 5), 'alcohol', True)
    journal_store.save_entry(pg, user, date(2026, 12, 5), 'meditation', False)
    journal_store.save_entry(pg, user, date(2026, 12, 5), 'alcohol', False)  # upsert
    journal_store.save_entry(pg, user, date(2026, 12, 6), 'sauna', True)
    journal_store.save_entry(pg, user, date(2026, 12, 6), 'sauna', None)     # clears
    assert journal_store.entries(pg, user, date(2026, 12, 1), TODAY) == [
        {'day': date(2026, 12, 5), 'tags': {'alcohol': False, 'meditation': False}}]
    with pytest.raises(ValueError):
        journal_store.save_entry(pg, user, TODAY, 'skydiving', True)
    view = journal_store.journal_day(pg, user, date(2026, 12, 5), TODAY)
    assert view['done'] and view['entries'] == {'alcohol': False, 'meditation': False}
    assert len(view['strip']) == 30 and view['strip'][-1] == {'day': '2026-12-07', 'done': False}
    assert [b['tag'] for b in view['behaviours']] == [b['tag'] for b in pf.DEFAULT_BEHAVIOURS]


def test_impact_is_cached_on_its_inputs(pg, monkeypatch):
    user = new_user(pg)
    for i in range(30):
        journal_store.save_entry(pg, user, TODAY - timedelta(days=30 - i), 'alcohol', i % 2 == 0)
    outs = outcome_days.impact_outcomes(outcomes_between(TODAY - timedelta(days=40), TODAY))
    calls = []
    real = pf.journal_impact
    monkeypatch.setattr(pf, 'journal_impact', lambda *a: calls.append(1) or real(*a))
    first = journal_store.impact(pg, user, TODAY, outs)
    assert journal_store.impact(pg, user, TODAY, outs) == first and len(calls) == 1
    journal_store.save_entry(pg, user, TODAY - timedelta(days=3), 'sauna', True)
    journal_store.impact(pg, user, TODAY, outs)
    assert len(calls) == 2
    assert first[0]['tag'] == 'alcohol' and first[0]['n_yes'] == 15


def test_insights_and_teaser_shapes():
    impacts = [{'tag': 'alcohol', 'status': 'ok', 'n_yes': 9, 'n_no': 20, 'effects': {
        m: {'n_yes': 9, 'n_no': 20, 'delta': -8.0, 'ci_low': -12.0, 'ci_high': -3.0, 'label': 'negative'}
        for m in pf.IMPACT_METRICS}},
        {'tag': 'sauna', 'status': 'ok', 'n_yes': 2, 'n_no': 20, 'effects': {
            m: {'n_yes': 2, 'n_no': 20, 'delta': None, 'ci_low': None, 'ci_high': None, 'label': 'not_enough_data'}
            for m in pf.IMPACT_METRICS}}]
    out = journal_store.insights(impacts, 'recovery')
    assert out['items'] == [{'key': 'alcohol', 'label': 'Alcohol', 'delta': -8.0, 'effect': 'negative', 'yes': 9,
                             'no': 20, 'ci': [-12.0, -3.0]}]
    assert out['needs_more'] == [{'key': 'sauna', 'label': 'Sauna', 'yes': 2, 'no': 20}] and out['unit'] == '%'
    assert journal_store.insights(impacts, 'hrv_z')['unit'] == 'SD'
    assert journal_store.teaser(impacts)['text'] == 'Your strongest effect so far: alcohol lowers next-day Recovery by 8%.'
    assert journal_store.teaser([])['ready'] is False


# --- reports -----------------------------------------------------------------------------------------------------

def test_reports_store_finished_final_periods_once(pg):
    user = new_user(pg)
    # Outcomes from Wed 2026-10-28; Thu 2026-11-19 not final yet; today is Mon 2026-12-07.
    outs = outcomes_between(date(2026, 10, 28), TODAY, unfinal={date(2026, 11, 19), TODAY})
    stored = report_store.finalize_ready(pg, user, TODAY, outs)
    assert '2026-W44' in stored and stored['2026-W44']['partial']   # starts mid-week at the first outcome day
    assert '2026-W47' not in stored                                   # holds the unfinal day
    assert '2026-W49' in stored and '2026-W50' not in stored          # the current week has not ended
    assert '2026-10' in stored and '2026-11' not in stored and '2026-12' not in stored
    kept = stored['2026-W49']
    # Never recomputed: changed outcomes leave a stored period alone; the held week stores once it is final.
    outs = {d: outcome(d, d != TODAY, recovery=5.0) for d in outs}
    again = report_store.finalize_ready(pg, user, TODAY, outs)
    assert again['2026-W49'] == kept and '2026-W47' in again and '2026-11' in again
    assert pg.execute("SELECT kind FROM reports WHERE user_id = %s AND period = '2026-11'", (user,)).fetchone() == ('month',)


def test_report_view_and_archive():
    outs = outcomes_between(date(2026, 10, 26), date(2026, 12, 6))
    rows = outcome_days.report_rows(outs)
    reports = {p: pf.build_report(p, rows) for p in ('2026-W47', '2026-W48', '2026-W49', '2026-11')}
    archive = report_store.archive(reports)
    assert [w['period'] for w in archive['weeks']] == ['2026-W49', '2026-W48', '2026-W47']
    assert [m['period'] for m in archive['months']] == ['2026-11']
    strain = {d.isoformat(): o.strain for d, o in outs.items()}
    view = report_store.view(reports, '2026-W48', strain)
    assert view['prev'] == '2026-W47' and view['next'] == '2026-W49' and view['kind'] == 'week'
    assert [d['key'] for d in view['dials']] == ['sleep', 'recovery', 'strain']
    assert view['dials'][0]['label'] == 'Avg hours vs. needed'
    assert view['best_worst'][0]['strain'] == strain[view['best_worst'][0]['day']]
    assert report_store.view(reports, '2026-W40') is None


# --- body profile ------------------------------------------------------------------------------------------------

def test_body_profile_validates_and_never_touches_strains_sex(pg):
    user = new_user(pg)
    user_profile.save_profile(pg, user, '1990-01-01', birth_date='1990-01-01', timezone_name='UTC')
    assert user_profile.body(pg, user) == {'sex': None, 'weight_kg': None}
    assert user_profile.save_body(pg, user, 'female', 61.5) == {'sex': 'female', 'weight_kg': 61.5}
    for sex, weight in (('other', 60), ('male', 10), ('male', 900), ('male', float('nan'))):
        with pytest.raises(ValueError):
            user_profile.save_body(pg, user, sex, weight)
    assert user_profile.profile(pg, user, TODAY)['sex'] == 'unknown'  # Strain's sex setting is unchanged
    assert user_profile.save_body(pg, user, None, None) == {'sex': None, 'weight_kg': None}
