"""pulse's own unit tests for the Phase 6 ports (pulse_features.py), in pytest.

Ported from pulse src/core/algorithms/sleepPlanner.test.ts, reports.test.ts, journalImpact.test.ts,
energyBank.test.ts, fitnessLevel.test.ts and src/core/scoring/forecast.test.ts. toBeCloseTo(x, d) is
|a - b| < 10^-d / 2.
"""
import math
from datetime import date, timedelta

import pytest

import pulse_features as pf


def close(a, b, digits):
    return abs(a - b) < 10 ** -digits / 2


# ── sleepPlanner.test.ts ────────────────────────────────────────────────────

def iso(d):
    return date(2026, 9, d)


NIGHTS = [pf.WakeNight(iso(17 + i), 540 if pf.is_weekend_day(iso(17 + i)) else 420, 0.9) for i in range(14)]


def plan(**over):
    args = dict(baseline_need_hours=8, effort=pf.effort_from_strain_scale(10), mean_effort_28=pf.effort_from_strain_scale(10),
                debt_min=0, nap_min=0, nights=NIGHTS, wake_day=date(2026, 10, 1))
    args.update(over)
    return pf.sleep_plan(**args)


def test_planner_need_is_baseline_without_debt_or_extra_strain():
    p = plan()
    assert close(p['need_min'], 480, 10)
    assert p['parts'] == {'baseline_min': 480, 'strain_min': 0, 'debt_min': 0, 'nap_min': 0}


def test_planner_debt_and_naps():
    assert close(plan(debt_min=60)['need_min'], 492, 10)
    assert close(plan(nap_min=30)['need_min'], 450, 10)


def test_planner_strain_term():
    assert close(plan(effort=pf.effort_from_strain_scale(16))['parts']['strain_min'], 6 * 0.05 * 60, 8)
    assert plan(effort=pf.effort_from_strain_scale(4))['parts']['strain_min'] == 0
    assert plan(effort=None)['parts']['strain_min'] == 0


def test_planner_bedtimes_order_and_values():
    p = plan()
    assert [x['share'] for x in p['plans']] == list(pf.PLANNER_SHARES)
    a, b, c = (x['bedtime_min'] for x in p['plans'])
    assert a < b < c
    assert close(a, 420 - 480 / 0.9, 8)
    assert close(p['plans'][0]['in_bed_min'], 533.33, 1)


def test_planner_weekday_and_weekend_wake_times():
    weekday = plan(wake_day=date(2026, 10, 1))
    weekend = plan(wake_day=date(2026, 10, 3))
    assert (weekday['weekend'], weekday['wake_min']) == (False, 420)
    assert (weekend['weekend'], weekend['wake_min']) == (True, 540)
    assert close(weekend['plans'][0]['bedtime_min'] - weekday['plans'][0]['bedtime_min'], 120, 10)


def test_planner_median_over_last_14_nights():
    older = [pf.WakeNight(iso(1 + i), 300, 0.5) for i in range(10)]
    odd = [pf.WakeNight(n.day, 480, None) if i == 0 else n for i, n in enumerate(NIGHTS)]
    p = plan(nights=older + odd)
    assert p['wake_min'] == 420
    assert p['efficiency'] == 0.9


def test_planner_fallbacks():
    weekdays = [n for n in NIGHTS if not pf.is_weekend_day(n.day)]
    assert plan(nights=weekdays, wake_day=date(2026, 10, 3))['wake_min'] == 420
    none = plan(nights=[])
    assert none['wake_min'] is None and none['plans'] == [] and none['efficiency'] == pf.PLANNER_DEFAULT_EFFICIENCY
    assert close(none['need_min'], 480, 10)


# ── forecast.test.ts ────────────────────────────────────────────────────────

STEADY = dict(recent_charge=[60] * 14, recent_effort=[50] * 14)


def test_forecast_needs_a_baseline():
    assert pf.forecast(recent_charge=[60] * (pf.FC_MIN_BASELINE_NIGHTS - 1), today_effort=50, planned_sleep_hours=8) is None
    assert pf.forecast(recent_charge=[60] * pf.FC_MIN_BASELINE_NIGHTS, today_effort=None, planned_sleep_hours=8) is not None
    assert pf.forecast(recent_charge=[], today_effort=50, planned_sleep_hours=8) is None


def test_forecast_neutral_day_and_strain():
    f = pf.forecast(**STEADY, today_effort=50, planned_sleep_hours=pf.FC_DEFAULT_NEED_HOURS)
    assert close(f['baseline'], 60, 9) and close(f['charge'], 60, 9) and f['nights'] == 14
    assert pf.forecast(**STEADY, today_effort=80, planned_sleep_hours=8)['charge'] < 60
    assert pf.forecast(**STEADY, today_effort=20, planned_sleep_hours=8)['charge'] > 60
    assert pf.forecast(**STEADY, today_effort=100, planned_sleep_hours=8)['charge'] >= 60 - pf.FC_STRAIN_ADJ_CAP
    f = pf.forecast(recent_charge=[60] * 14, recent_effort=[], today_effort=100, planned_sleep_hours=8)
    assert close(f['charge'], 60, 9)


def test_forecast_sleep_terms():
    assert pf.forecast(**STEADY, today_effort=50, planned_sleep_hours=4)['charge'] < 60
    plenty = pf.forecast(**STEADY, today_effort=50, planned_sleep_hours=12)
    just_over = pf.forecast(**STEADY, today_effort=50, planned_sleep_hours=10)
    assert close(plenty['charge'], just_over['charge'], 9)
    assert pf.forecast(**STEADY, today_effort=50, planned_sleep_hours=-3)['planned_sleep_hours'] == 0


def test_forecast_ranges_bands_and_confidence():
    f = pf.forecast(recent_charge=[8] * 14, recent_effort=[50] * 14, today_effort=100, planned_sleep_hours=0)
    assert 0 <= f['charge'] <= 100 and f['low'] >= 0 and f['high'] <= 100
    thin = pf.forecast(recent_charge=[60] * 6, recent_effort=[50] * 14, today_effort=50, planned_sleep_hours=8)
    assert close(thin['band'], pf.FC_MIN_BAND_POINTS + pf.FC_THIN_BAND_POINTS, 9) and thin['confidence'] == 'building'
    solid = pf.forecast(**STEADY, today_effort=50, planned_sleep_hours=8, need_nights=pf.FC_SOLID_NEED_NIGHTS)
    assert solid['confidence'] == 'solid' and close(solid['band'], pf.FC_MIN_BAND_POINTS, 9)
    assert pf.forecast(**STEADY, today_effort=50, planned_sleep_hours=8, need_nights=0)['confidence'] == 'building'


def test_forecast_downswing_is_damped():
    falling = [80 - 2 * i for i in range(14)]
    f = pf.forecast(recent_charge=falling, recent_effort=[50] * 14, today_effort=50, planned_sleep_hours=8)
    assert f['charge'] > falling[-1]


def test_forecast_helpers():
    assert close(pf.mean([2, 4, 6]), 4, 9) and pf.mean([]) == 0
    assert pf.sample_sd([10]) == 0 and close(pf.sample_sd([2, 4, 6]), 2, 9)
    assert close(pf.least_squares_slope([1, 2, 3, 4]), 1, 9) and pf.least_squares_slope([5]) == 0
    for x, lo, hi in ((0.0, -0.0, 1), (-0.0, 0.0, 1), (0.0, -1, -0.0), (-0.0, -1, 0.0)):
        assert math.copysign(1, pf.clamp(x, lo, hi)) == math.copysign(1, x)
    assert pf.clamp(-1.01, -1, 1) == -1 and pf.clamp(0.25, -1, 1) == 0.25 and pf.clamp(1.01, -1, 1) == 1


# ── journalImpact.test.ts ───────────────────────────────────────────────────

def _journal_fixture():
    start, n = date(2026, 7, 1), 91
    s = 12345.0

    def noise():  # JavaScript doubles: the product overflows 2^53 exactly as in the original
        nonlocal s
        s = (s * 1103515245 + 12345) % 2 ** 31
        return (s / 2 ** 31) * 2 - 1
    entries, outcomes = [], []
    for i in range(n):
        day = start + timedelta(days=i)
        entries.append({'day': day, 'tags': {'alcohol': i % 4 == 1, 'coin_flip': 1 if (i * 7) % 3 == 0 else 0,
                                             'rare': i in (10, 20)}})
        drank = (i - 1) % 4 == 1
        outcomes.append({'day': day, 'recovery': 65 + 12 * noise() - (15 if drank else 0),
                         'hrv_z': 0.6 * noise() - (1 if drank else 0),
                         'sleep_perf': 85 + 6 * noise() - (8 if drank else 0)})
    return entries, outcomes, start + timedelta(days=n - 1)


ENTRIES, OUTCOMES, AS_OF = _journal_fixture()
IMPACT = pf.journal_impact(ENTRIES, OUTCOMES, AS_OF)
BY_TAG = {t['tag']: t for t in IMPACT}


def test_impact_not_enough_data():
    rare = BY_TAG['rare']
    assert rare['status'] == 'not_enough_data' and rare['n_yes'] == 2
    assert rare['effects']['recovery']['label'] == 'not_enough_data'
    assert rare['effects']['recovery']['delta'] is None and rare['effects']['recovery']['n_yes'] == 2


def test_impact_negative_effect():
    a = BY_TAG['alcohol']
    assert a['status'] == 'ok' and a['n_yes'] + a['n_no'] == 90
    for m in ('recovery', 'hrv_z', 'sleep_perf'):
        e = a['effects'][m]
        assert e['label'] == 'negative' and e['ci_high'] < 0 and e['ci_low'] < e['delta']
    assert close(a['effects']['recovery']['delta'], -15, -1)


def test_impact_unrelated_tag_and_ranking():
    assert BY_TAG['coin_flip']['status'] == 'ok'
    assert BY_TAG['coin_flip']['effects']['recovery']['label'] == 'no_clear_effect'
    assert [t['tag'] for t in IMPACT] == ['alcohol', 'coin_flip', 'rare']


def test_impact_deterministic_and_windowed():
    assert pf.journal_impact(list(reversed(ENTRIES)), list(reversed(OUTCOMES)), AS_OF) == IMPACT
    assert pf.journal_impact(ENTRIES, OUTCOMES, AS_OF + timedelta(days=200)) == []


def test_impact_missing_outcome_drops_only_that_metric():
    sparse = [{**o, 'hrv_z': None} if i % 2 else o for i, o in enumerate(OUTCOMES)]
    a = next(t for t in pf.journal_impact(ENTRIES, sparse, AS_OF) if t['tag'] == 'alcohol')
    assert a['effects']['recovery']['n_yes'] + a['effects']['recovery']['n_no'] == 90
    assert a['effects']['hrv_z']['n_yes'] + a['effects']['hrv_z']['n_no'] == 45


def test_prng_matches_javascript_reference_values():
    # Values printed by Node.js for pulse's mulberry32 and hash (journalImpact.ts).
    nxt = pf.mulberry32(1)
    assert [round(nxt() * 2 ** 32) for _ in range(3)] == [2693262067, 11749833, 2265367787]
    assert (pf.fnv_hash(''), pf.fnv_hash('a'), pf.fnv_hash('alcohol:recovery')) == (2166136261, 3826002220, 79457190)
    seeded = pf.mulberry32(79457190)
    assert (seeded(), seeded()) == (0.7138809862080961, 0.9878155197948217)


# ── reports.test.ts ─────────────────────────────────────────────────────────

def row(day, recovery, **extra):
    r = dict(day=day, recovery=recovery, strain=10, sleep_perf=80, sleep_hours=7, hrv=50, rhr=55, acwr=None,
             sleep_consistency=80)
    r.update(extra)
    return r


PREV = [row(date(2026, 9, 21) + timedelta(days=i), 50, strain=8, hrv=45) for i in range(7)]
WEEK = [row(date(2026, 9, 28) + timedelta(days=i), 30 + 10 * i, strain=12, acwr=1.4 if i == 6 else 1) for i in range(7)]
ROWS = [row(date(2026, 10, 5), 60), row(date(2026, 10, 6), None)] + WEEK + PREV


def test_iso_weeks_and_months():
    assert pf.iso_week(date(2026, 9, 28)) == '2026-W40'
    assert pf.iso_week(date(2026, 10, 4)) == '2026-W40'
    assert pf.iso_week(date(2026, 10, 5)) == '2026-W41'
    assert pf.iso_week(date(2026, 1, 1)) == '2026-W01'
    assert pf.iso_week(date(2027, 1, 1)) == '2026-W53'
    assert pf.iso_week(date(2027, 1, 4)) == '2027-W01'
    assert pf.period_bounds('2026-W40') == (date(2026, 9, 28), date(2026, 10, 4))
    assert pf.period_bounds('2026-W53') == (date(2026, 12, 28), date(2027, 1, 3))
    assert pf.period_bounds('2026-02') == (date(2026, 2, 1), date(2026, 2, 28))
    assert pf.period_bounds('2028-02') == (date(2028, 2, 1), date(2028, 2, 29))
    assert pf.period_bounds('2026-12') == (date(2026, 12, 1), date(2026, 12, 31))


def test_full_week_report():
    r = pf.build_report('2026-W40', ROWS)
    assert (r['kind'], r['start'], r['end'], r['partial'], r['days']) == ('week', '2026-09-28', '2026-10-04', False, 7)
    assert r['averages']['recovery'] == 60 and r['deltas']['recovery'] == 10
    assert r['deltas']['strain'] == 4 and r['deltas']['hrv'] == 5 and r['deltas']['sleep_hours'] == 0
    assert r['best'] == {'day': '2026-10-04', 'recovery': 90}
    assert r['worst'] == {'day': '2026-09-28', 'recovery': 30}
    assert r['training_balance'] == {'acwr': 1.4, 'status': 'LOAD_BUILDING_FAST'}
    assert r['sleep_consistency'] == 80


def test_band_counts():
    assert pf.build_report('2026-W40', ROWS)['bands'] == {'red': 1, 'yellow': 3, 'green': 3}
    w41 = pf.build_report('2026-W41', ROWS)
    assert w41['days'] == 2 and sum(w41['bands'].values()) == 1


def test_partial_periods():
    assert pf.build_report('2026-W41', ROWS)['partial'] is True
    assert pf.build_report('2026-W39', ROWS)['partial'] is False
    assert pf.build_report('2026-09', ROWS)['partial'] is True
    assert pf.build_report('2026-W39', ROWS)['deltas']['recovery'] is None


def test_months():
    sep, oct_ = pf.build_report('2026-09', ROWS), pf.build_report('2026-10', ROWS)
    assert (sep['kind'], sep['start'], sep['end'], sep['days']) == ('month', '2026-09-01', '2026-09-30', 10)
    assert (oct_['end'], oct_['days'], oct_['partial']) == ('2026-10-31', 6, True)
    assert close(sep['averages']['recovery'], 470 / 10, 10)
    assert close(oct_['averages']['recovery'], 360 / 5, 10)
    assert close(oct_['deltas']['recovery'], 72 - 47, 10)
    assert pf.report_periods(ROWS) == ['2026-W39', '2026-W40', '2026-W41', '2026-09', '2026-10']


def test_top_impacts():
    def impact(tag, delta, label):
        return {'tag': tag, 'effects': {'recovery': {'delta': delta, 'label': label}}}
    impacts = [impact('a', -3, 'negative'), impact('b', 9, 'no_clear_effect'), impact('c', 5, 'positive'),
               impact('d', -12, 'negative'), impact('e', 4, 'positive')]
    assert [t['tag'] for t in pf.build_report('2026-W40', ROWS, impacts)['top_impacts']] == ['d', 'c', 'e']


def test_empty_period():
    r = pf.build_report('2025-W01', ROWS)
    assert (r['days'], r['partial'], r['best'], r['worst'], r['training_balance'], r['sleep_consistency']) == \
        (0, True, None, None, None, None)
    assert r['averages']['recovery'] is None and r['bands'] == {'red': 0, 'yellow': 0, 'green': 0}


def test_acwr_as_readiness_computes_it():
    assert pf.acwr([10] * 13) is None
    assert pf.acwr([10] * 14) == 1.0
    assert close(pf.acwr([None] * 3 + [10] * 21 + [20] * 7), 20 / ((21 * 10 + 7 * 20) / 28), 12)
    assert pf.acwr_band(0.79) == 'LOAD_RAMPING_DOWN' and pf.acwr_band(1.3) == 'LOAD_BUILDING_FAST'
    assert pf.acwr_band(1.5) == 'LOAD_SPIKING' and pf.acwr_band(1.0) == 'LOAD_SWEET_SPOT'


# ── energyBank.test.ts ──────────────────────────────────────────────────────

EB_START = 1_790_000_000 - (1_790_000_000 % 86_400)
N = 1440


def ts(h, minute=0):
    return EB_START + (h * 60 + minute) * 60


def fill(v, f=lambda m: None):
    return [f(m) if f(m) is not None else v for m in range(N)]


def day(**over):
    args = dict(start=EB_START, wake=ts(7), until=ts(23), recovery=70, sleep_performance=80, load=fill(0),
                stress=fill(1.5), naps=[])
    args.update(over)
    return pf.energy_bank(**args)


def in_hour(h):
    return lambda m: h * 60 <= m < (h + 1) * 60


def test_energy_bank_start_and_basal_drain():
    r = day()
    assert close(r['start_level'], 0.6 * 70 + 0.4 * 80, 10)
    assert r['curve'][7 * 60 - 1] is None
    assert close(r['curve'][7 * 60], 74 - pf.EB_K0, 10)
    assert r['curve'][23 * 60] is None
    assert close(r['current'], 74 - 16 * 60 * pf.EB_K0, 8)


def test_energy_bank_workout_drain():
    rest = day()
    load = fill(0, lambda m: 3 if in_hour(18)(m) else None)
    workout = day(load=load, workouts=[(ts(18), ts(19), 'Tempo run')])
    assert workout['current'] < rest['current']
    assert close(rest['current'] - workout['current'], 60 * 3 * pf.EB_K1, 8)
    top = workout['top_drains'][0]
    assert (top['label'], top['kind'], top['start'], top['end']) == ('Tempo run', 'workout', ts(18), ts(19))


def test_energy_bank_stress():
    base = day()['current']
    assert day(stress=fill(1.5, lambda m: 2.5 if in_hour(10)(m) else None))['current'] < base
    assert day(stress=fill(1.5, lambda m: 0.3 if in_hour(10)(m) else None))['current'] > base
    assert close(day(stress=[None] * N)['current'], base, 10)


def test_energy_bank_nap():
    nap = (ts(14), ts(14, 30))
    without, with_nap = day(), day(naps=[nap])
    assert with_nap['current'] > without['current']
    assert with_nap['curve'][14 * 60 + 29] > with_nap['curve'][14 * 60 - 1]


def test_energy_bank_bounds():
    drained = day(load=fill(5), stress=fill(3))
    assert drained['current'] == 0
    full = day(recovery=100, sleep_performance=100, naps=[(ts(7), ts(23))])
    assert full['current'] == 100
    for r in (drained, full):
        assert all(0 <= v <= 100 for v in r['curve'] if v is not None)


def test_energy_bank_until():
    r = day(until=ts(12))
    assert r['curve'][12 * 60 - 1] == r['current'] and r['curve'][12 * 60] is None


def test_energy_bank_top_drains():
    load = fill(0, lambda m: 1 if (540 <= m < 550 or 553 <= m < 560) else 1 if 900 <= m < 903 else 4 if in_hour(18)(m) else None)
    stress = fill(1.5, lambda m: 2.5 if 600 <= m < 640 else None)
    r = day(load=load, stress=stress, workouts=[(ts(18), ts(19), 'Intervals')])
    assert [d['label'] for d in r['top_drains']] == ['Intervals', 'Stress', 'Activity']
    assert (r['top_drains'][2]['start'], r['top_drains'][2]['end']) == (ts(9), ts(9, 20))
    assert close(r['top_drains'][2]['amount'], 17 * pf.EB_K1, 10)


def test_minute_load():
    assert pf.minute_load([None, 100, 110, 125, 150, 170], 60, 160) == [None, 0, 1, 2, 5, 5]


# ── fitnessLevel.test.ts ────────────────────────────────────────────────────

@pytest.mark.parametrize('vo2, age, sex, pct', [
    (48.0, 25, 'male', 50), (49.2, 35, 'male', 75), (31.9, 49, 'male', 25), (16.3, 72, 'male', 5),
    (51.3, 20, 'female', 90), (23.4, 52, 'female', 50), (23.8, 60, 'female', 75)])
def test_vo2max_percentile_published(vo2, age, sex, pct):
    assert close(pf.vo2max_percentile(vo2, age, sex), pct, 10)


def test_vo2max_percentile_interpolates_and_clamps():
    assert close(pf.vo2max_percentile((48.0 + 55.2) / 2, 25, 'male'), 62.5, 10)
    assert close(pf.vo2max_percentile(30.2 + (36.1 - 30.2) * 0.2, 33, 'female'), 55, 10)
    assert close(pf.vo2max_percentile(10, 30, 'male'), 5, 10)
    assert close(pf.vo2max_percentile(90, 30, 'male'), 95, 10)
    assert close(pf.vo2max_percentile(48.0, 18, 'male'), 50, 10)
    assert close(pf.vo2max_percentile(18.3, 85, 'female'), 50, 10)
    for rows in pf.FRIEND_TREADMILL.values():
        for r in rows:
            assert all(r[i] > r[i - 1] for i in range(1, len(r)))


def test_fitness_category_cuts():
    for pct, cat in ((19.99, 'poor'), (20, 'fair'), (39.99, 'fair'), (40, 'good'), (59.99, 'good'),
                     (60, 'excellent'), (79.99, 'excellent'), (80, 'superior')):
        assert pf.fitness_category(pct) == cat
    assert close(pf.fitness_level(49.2, 35, 'male')['percentile'], 75, 10)
    assert pf.fitness_level(49.2, 35, 'male')['category'] == 'excellent'
    assert pf.fitness_level(16.0, 45, 'female') == {'percentile': 5, 'category': 'poor'}


def test_reference_vo2max():
    assert close(pf.reference_vo2max(35, 'male'), 49.2, 10)
    assert close(pf.reference_vo2max(40, 'male'), (49.2 + 45.0) / 2, 10)
    assert close(pf.reference_vo2max(20, 'male'), 55.2, 10)
    assert close(pf.reference_vo2max(85, 'female'), 20.8, 10)
