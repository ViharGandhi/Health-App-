"""pulse's own unit tests for the Phase 4 ports, in pytest (pulse_scoring.py).

Ported from pulse src/core/algorithms/stress.test.ts, sleepRegularity.test.ts, src/core/scoring/sleep.test.ts
(RestNeedTest, plan scenarios: need, SleepDebtTest), baselines.test.ts (plan scenarios) and
src/server/queries/metric.test.ts (steps goal). toBeCloseTo(x, d) is |a - b| < 10^-d / 2.
"""
from datetime import date, timedelta

import pytest

import pulse_scoring as ps


def close(a, b, digits):
    return abs(a - b) < 10 ** -digits / 2


# ── stress.test.ts ──────────────────────────────────────────────────────────

START = 1_790_000_000 - (1_790_000_000 % 86_400)  # a UTC midnight
N = 1440
TRUSTED = ps.BaselineState(70, 4 / 1.253, 30, 0, 'trusted')


def hr_from(bpm):
    """Four readings a minute at bpm(m); None skips the minute."""
    return [(START + m * 60 + s, b) for m in range(N) if (b := bpm(m)) is not None for s in (0, 15, 30, 45)]


def run(hr=None, steps=(), excluded=(), baseline=TRUSTED):
    return ps.stress(START, START + N * 60, hr_from(lambda m: 70) if hr is None else hr, list(steps) if not isinstance(steps, dict) else steps,
                     list(excluded), baseline)


def at(h, minute=0):
    return h * 60 + minute


def test_stress_level_maps_z0_near_0_and_3sigma_above_2():
    assert close(ps.stress_level(0), 0.286, 3)
    assert close(ps.stress_level(3), 2.714, 3)
    assert ps.stress_level(ps.STRESS_Z0) == 1.5
    assert ps.stress_level(-50) >= 0
    assert ps.stress_level(50) <= 3


def test_a_still_minute_at_baseline_reads_near_0():
    r = run()
    assert r.minutes[at(10)] < 0.5
    assert r.provisional is False
    assert close(r.sigma_bpm, 4, 10)


def test_a_still_minute_at_plus_3_sigma_reads_at_least_2():
    r = run(hr=hr_from(lambda m: 82 if m == at(10) else 70))
    assert r.minutes[at(10)] >= 2


def test_excludes_minutes_with_steps_within_2_minutes():
    steps = {at(12): 30}
    r = run(steps=steps)
    for d in range(-2, 3):
        assert r.minutes[at(12) + d] is None
    assert r.minutes[at(12) - 3] is not None
    assert r.minutes[at(12) + 3] is not None


def test_excludes_workout_and_sleep_minutes_including_partly_covered_ones():
    workout = (START + at(18) * 60 + 30, START + at(19) * 60)
    sleep = (START, START + at(7) * 60)
    r = run(excluded=[workout, sleep])
    assert r.minutes[at(18)] is None
    assert r.minutes[at(18, 59)] is None
    assert r.minutes[at(19)] is not None
    assert all(v is None for v in r.minutes[:at(7)])
    assert r.minutes[at(7)] is not None


def test_minutes_without_hr_are_not_scored():
    r = run(hr=hr_from(lambda m: None if m < at(9) else 70))
    assert r.minutes[at(8, 59)] is None
    assert r.hourly[8] is None
    assert close(r.hourly[9], ps.stress_level(0), 10)


def test_falls_back_to_the_fixed_sigma_marked_provisional_while_the_baseline_is_not_usable():
    calibrating = ps.BaselineState(70, 4 / 1.253, 2, 0, 'calibrating')
    r = run(baseline=calibrating, hr=hr_from(lambda m: 82 if m == at(10) else 70))
    assert r.provisional is True
    assert close(r.sigma_bpm, 15 / 1.96, 10)
    assert r.reference_hr == 70
    assert close(r.minutes[at(10)], ps.stress_level(12 / (15 / 1.96)), 10)


def test_with_no_accepted_baseline_day_scores_against_todays_own_aggregate():
    empty = ps.BaselineState(97.5, 3, 0, 1, 'calibrating')
    # Waking hours 06–21 at 60 + hour: P10 of 66..81 is 67.5.
    r = run(baseline=empty, hr=hr_from(lambda m: 60 + m // 60))
    assert close(r.day_aggregate, 67.5, 10)
    assert close(r.reference_hr, 67.5, 10)
    assert r.provisional is True


def test_day_aggregate_is_p10_of_waking_hours_with_enough_still_minutes():
    # Hour 6 has HR 50 but is mostly moving, so it drops out.
    steps = {m: 10 for m in range(at(6), at(6, 50))}
    r = run(steps=steps, hr=hr_from(lambda m: 50 if m < at(7) else 70))
    assert r.day_aggregate == 70


def test_summarises_minutes_by_band_the_hourly_means_and_the_average():
    # 10:00–10:29 at +3σ (high), 10:30–10:59 at +1.5σ (1.5, medium), the rest at baseline (low).
    hr = hr_from(lambda m: 82 if at(10) <= m < at(10, 30) else 76 if at(10, 30) <= m < at(11) else 70)
    r = run(hr=hr)
    assert r.high_min == 30
    assert r.medium_min == 30
    assert r.low_min == N - 60
    assert len(r.hourly) == 24
    assert close(r.hourly[10], (ps.stress_level(3) + 1.5) / 2, 10)
    assert close(r.average, (30 * ps.stress_level(3) + 30 * 1.5 + (N - 60) * ps.stress_level(0)) / N, 10)


def test_an_empty_day_scores_nothing():
    r = run(hr=[])
    assert r.average is None
    assert r.low_min + r.medium_min + r.high_min == 0
    assert r.day_aggregate is None


def test_minute_mean_hr_averages_each_minute_and_ignores_samples_outside_the_grid():
    hr = [(START - 1, 200), (START, 60), (START + 59, 70), (START + 120, 80), (START + 180, 200)]
    assert ps.minute_mean_hr(hr, START, START + 180) == [65, None, 80]


def test_two_passes_match_pulse_stage1_then_stage2():
    """stage1 keeps the still minutes; stage2 re-scores only them, as pulse's pipeline does."""
    hr = hr_from(lambda m: 82 if at(10) <= m < at(10, 30) else 70)
    s1 = ps.stage1(START, START + N * 60, hr, {at(12): 30}, [(START, START + at(7) * 60)])
    assert s1.hr_count == N * 4 and s1.hr_minutes_am == 720 and s1.hr_minutes_pm == 720
    assert s1.still[at(6, 59)] is None and s1.still[at(12)] is None and s1.still[at(10)] == 82
    st, row = ps.stage2(START, START + N * 60, s1.still, [70.0] * 20)
    direct = run(hr=hr, steps={at(12): 30}, excluded=[(START, START + at(7) * 60)],
                 baseline=ps.fold_daytime_baseline([70.0] * 20))
    assert st.minutes == direct.minutes
    assert row['high_min'] == 30 and row['longest_high'] == {'start': START + at(10) * 60, 'minutes': 30}
    assert row['latest'] == {'ts': START + (N - 1) * 60, 'value': st.minutes[-1]}


# ── baselines.test.ts: plan scenarios ───────────────────────────────────────

def repeat(v, n):
    return [v] * n


def test_fold_3_nights_unusable_4_usable_14_trusted():
    assert ps.fold_history(repeat(50, 3), ps.HRV_CFG).status == 'calibrating'
    assert not ps.is_usable(ps.fold_history(repeat(50, 3), ps.HRV_CFG))
    assert ps.fold_history(repeat(50, 4), ps.HRV_CFG).status == 'provisional'
    assert ps.is_usable(ps.fold_history(repeat(50, 4), ps.HRV_CFG))
    assert ps.fold_history(repeat(50, 13), ps.HRV_CFG).status == 'provisional'
    assert ps.is_trusted(ps.fold_history(repeat(50, 14), ps.HRV_CFG))


def test_fold_young_regime_half_life_3_spread_inflated_no_hard_reject():
    young = ps.fold_history(repeat(50, 4), ps.HRV_CFG)
    assert (young.baseline, young.spread, young.n_valid) == (50, 5, 4)
    s = ps.update(young, 80, ps.HRV_CFG)
    lb = 1 - 0.5 ** (1 / ps.EARLY_HALF_LIFE_B)
    ls = 1 - 0.5 ** (1 / 21)
    assert s.n_valid == 5
    assert close(s.baseline, 50 + 30 * lb, 12)
    assert close(s.spread, max(5, ls * abs(80 - s.baseline) + (1 - ls) * 5), 12)
    assert close(ps.update(young, 100, ps.HRV_CFG).baseline, 50 + 37.5 * lb, 12)


def test_fold_after_8_nights_a_far_value_is_rejected():
    settled = ps.fold_history(repeat(50, 8), ps.HRV_CFG)
    s = ps.update(settled, 80, ps.HRV_CFG)
    assert s == ps.BaselineState(settled.baseline, settled.spread, settled.n_valid, 0, settled.status)
    lb = ps.lam(ps.HRV_CFG.half_life_b)
    assert close(ps.update(settled, 80, ps.HRV_CFG, False).baseline, lb * 65 + (1 - lb) * 50, 12)


def test_fold_stale_after_more_than_14_missing_nights_and_back_when_data_resumes():
    trusted = ps.fold_history(repeat(50, 14), ps.HRV_CFG)
    assert ps.fold_history(repeat(50, 14) + repeat(None, 14), ps.HRV_CFG).status == 'trusted'
    s = ps.fold_history(repeat(50, 14) + repeat(None, 15), ps.HRV_CFG)
    assert s.status == 'stale' and not ps.is_usable(s)
    s = ps.update(s, 50, ps.HRV_CFG)
    assert s.status == 'trusted' and s.n_valid == trusted.n_valid + 1
    s = ps.fold_history(repeat(50, 5) + repeat(None, 15), ps.HRV_CFG)
    assert s.status == 'stale'
    assert ps.update(s, 50, ps.HRV_CFG).status == 'provisional'


def test_fold_out_of_range_values_skip_and_the_empty_history_is_the_midpoint():
    s = ps.fold_history([45, -1, 0, 999], ps.HRV_CFG)
    assert (s.baseline, s.n_valid, s.nights_since_update) == (45, 1, 3)
    assert ps.fold_history([], ps.RESTING_HR_CFG) == ps.BaselineState(75, 2, 0, 0, 'calibrating')


def test_daytime_fold_converges_to_the_personal_floor_and_leading_gaps_do_not_matter():
    b = ps.fold_daytime_baseline(repeat(65.0, 12))
    assert close(b.baseline, 65, 6) and ps.is_usable(b)
    assert ps.fold_daytime_baseline(repeat(None, 30) + repeat(65.0, 12)) == b
    assert not ps.is_usable(ps.fold_daytime_baseline(repeat(65.0, 3)))


# ── sleepRegularity.test.ts ─────────────────────────────────────────────────

H = 3600
DAY = 24 * H
WS = 1_790_000_000 - (1_790_000_000 % DAY)


def sess(i, a, b):
    return (WS + i * DAY + a * H, WS + i * DAY + b * H)


def test_sri_an_identical_schedule_every_day_gives_100():
    assert ps.sleep_regularity_index([sess(i - 1, 23, 31) for i in range(8)], WS) == 100


def test_sri_schedules_12h_apart_on_alternate_days_show_as_0():
    sri = ps.sleep_regularity_index([sess(i, 0, 8) if i % 2 == 0 else sess(i, 12, 20) for i in range(7)], WS)
    assert close(sri, -100 / 3, 10)
    assert ps.sri_display(sri) == 0
    assert ps.sri_consistency(sri) == 0


def test_sri_pairs_touching_a_day_without_data_are_excluded():
    sessions = [sess(i, 0, 8) for i in (0, 1, 2, 4, 5, 6)]
    assert ps.sleep_regularity_index(sessions, WS, [True, True, True, False, True, True, True]) == 100
    assert close(ps.sleep_regularity_index(sessions, WS), -100 + 200 * (1 - 960 / (6 * 1440)), 10)


def test_sri_no_pair_of_consecutive_covered_days_gives_none():
    assert ps.sleep_regularity_index([sess(0, 0, 8)], WS, [True, False, True]) is None
    assert ps.sleep_regularity_index([], WS, [True]) is None


def test_sri_a_nap_counts_as_sleep():
    sri = ps.sleep_regularity_index([sess(i, 0, 8) for i in range(7)] + [sess(3, 14, 15)], WS)
    assert close(sri, -100 + 200 * (1 - 120 / (6 * 1440)), 10)


def test_sri_sessions_outside_the_window_are_ignored():
    assert ps.sleep_regularity_index([sess(i, 0, 8) for i in range(7)] + [sess(-3, 10, 12), sess(9, 10, 12)], WS) == 100


def test_sri_display_helpers_clip_at_0_and_scale():
    assert ps.sri_display(-20) == 0
    assert ps.sri_display(85) == 85
    assert ps.sri_consistency(85) == 0.85
    assert ps.sri_consistency(None) is None


def test_sri_coverage_is_pm_of_the_day_plus_am_of_the_next():
    d = date(2026, 11, 20)
    minutes = {d - timedelta(days=k): (400, 400) for k in range(8)}
    assert ps.sri_covered(minutes, d) == [True] * 7
    minutes[d - timedelta(days=3)] = (300, 400)  # period 3: pm(d-4) 400 + am(d-3) 300 < 720
    assert ps.sri_covered(minutes, d) == [True, True, True, False, True, True, True]


# ── sleep.test.ts: need ─────────────────────────────────────────────────────

def test_need_a_chronic_under_sleeper_stays_at_the_floor():
    assert ps.personalized_need_hours(repeat(5.5, 14), 30) >= 7


def test_need_a_normal_sleeper_reflects_unrestricted_nights():
    need = ps.personalized_need_hours([7.2, 7.8, 8.1, 7.5, 8.4, 7.9, 8.0, 7.6, 8.2, 7.7], 35)
    assert 7.8 <= need <= 9.5


def test_need_cold_start_returns_the_population_default():
    assert close(ps.personalized_need_hours([7, 8, 6.5], 30), ps.DEFAULT_SLEEP_NEED_HOURS, 3)


def test_need_caps_a_long_sleeper_minors_get_a_higher_floor():
    assert ps.personalized_need_hours(repeat(11, 10), 40) <= 9.5
    assert ps.personalized_need_hours(repeat(6, 10), 15) >= 8
    assert ps.personalized_need_hours(repeat(5, 10), None) >= 7
    assert ps.personalized_need_hours(repeat(6, 10), 15) == 9.0


def test_need_zero_and_negative_nights_are_ignored():
    assert ps.personalized_need_hours([0, -1, 7.5, 8, 7.8, 8.2, 7.6, 8.1, 7.9, 8.3, 0], 30) >= 7.5


def test_need_plan_scenarios():
    assert ps.personalized_need_hours([9.5] * 6, 30) == 8
    assert ps.personalized_need_hours(repeat(6, 7), 30) == 8
    assert ps.personalized_need_hours(repeat(12, 7), 30) == ps.MAX_NEED_HOURS
    assert ps.personalized_need_hours([7, 8, 9, 10, 11, 12, 13], 30) == 9.5
    assert close(ps.personalized_need_hours([8.0, 8.1, 8.2, 8.3, 8.4, 8.5, 8.6], 30), 8.45, 12)


# ── sleep.test.ts: SleepDebtTest ────────────────────────────────────────────

EPS = 9


def test_debt_on_target_nets_to_zero():
    l = ps.ledger([('2026-06-01', 480), ('2026-06-02', 480), ('2026-06-03', 480)], 8)
    assert (l['night_count'], l['is_debt'], l['need_min']) == (3, False, 480)
    assert close(l['balance_min'], 0, EPS)


def test_debt_carries_at_55_percent_and_a_surplus_does_not_bank():
    l = ps.ledger([('2026-06-01', 360), ('2026-06-02', 540), ('2026-06-03', 420)], 8)
    assert close(l['balance_min'], -33, EPS)
    assert l['is_debt'] is True
    assert close(l['magnitude_min'], 33, EPS)
    assert [n['delta_min'] for n in l['nights']] == [-120, 60, -60]


def test_debt_skips_no_data_nights():
    l = ps.ledger([('2026-06-01', 480), ('2026-06-02', None), ('2026-06-03', 0), ('2026-06-04', 420)], 8)
    assert l['night_count'] == 2
    assert close(l['balance_min'], -33, EPS)
    assert [n['day'] for n in l['nights']] == ['2026-06-01', '2026-06-04']


def test_debt_the_window_cap_keeps_the_most_recent_14():
    series = [(f'2026-06-{i + 1:02d}', 420) for i in range(16)]
    l = ps.ledger(series, 8, 14)
    assert l['night_count'] == 14
    assert close(l['balance_min'], -73.3, EPS)
    assert l['nights'][0]['day'] == '2026-06-03'
    assert l['nights'][-1]['day'] == '2026-06-16'


def test_debt_empty_ledger_and_default_8h_need():
    assert ps.ledger([])['night_count'] == 0 and ps.ledger([])['nights'] == []
    assert close(ps.ledger([])['balance_min'], 0, EPS)
    assert ps.ledger([('2026-06-01', None)])['night_count'] == 0
    l = ps.ledger([('2026-06-01', 420)])
    assert l['need_min'] == ps.DEFAULT_SLEEP_NEED_HOURS * 60
    assert close(l['balance_min'], -33, EPS)


def test_debt_nap_minutes_add_repayment_credit():
    credited = ps.credited_sleep_min(392, 48)
    assert credited == 440
    assert close(ps.ledger([('2026-06-01', credited)], 8)['balance_min'], -22, EPS)
    assert ps.credited_sleep_min(None, 48) is None
    assert ps.credited_sleep_min(0, 48) is None
    assert ps.credited_sleep_min(392, -10) == 392


def test_debt_under_ten_minutes_clears_exactly_ten_remains():
    assert close(ps.ledger([('2026-06-01', 480 - 9.9 / 0.55)], 8)['balance_min'], 0, EPS)
    assert close(ps.ledger([('2026-06-01', 480 - 10 / 0.55)], 8)['balance_min'], -10, EPS)


def test_debt_meeting_need_including_the_current_debt_clears_it():
    l = ps.ledger([('2026-06-01', 360), ('2026-06-02', 546)], 8)
    assert close(l['balance_min'], 0, EPS)
    assert l['is_debt'] is False


def test_round1_is_half_away_from_zero():
    assert ps.round1(0.25) == 0.3 and ps.round1(-0.25) == -0.3 and ps.round1(18.249) == 18.2


def test_sleep_debt_uses_prior_main_nights_for_need_and_yesterdays_naps_for_credit():
    d0 = date(2026, 6, 1)
    nights = [ps.SleepNight(d0 + timedelta(days=i), 420.0) for i in range(10)]
    nights[8] = ps.SleepNight(nights[8].day, 420.0, nap_asleep_min=40.0)  # the nap credits day 9's night
    nights.append(ps.SleepNight(d0 + timedelta(days=10), None, 30.0))  # a nap-only day: no main sleep
    r = ps.sleep_debt(nights, d0 + timedelta(days=9), 30)
    assert r.need_hours == 8.0 and r.need_nights == 9 and r.tonight_need_hours == 8.0
    assert r.credited_min == 460.0
    series = [(n.day.isoformat(), 420.0) for n in nights[:9]] + [(nights[9].day.isoformat(), 460.0)]
    assert r.debt_min == ps.ledger(series, 8.0)['magnitude_min']
    assert ps.sleep_debt(nights, d0 + timedelta(days=10), 30).credited_min is None


# ── Streaks ─────────────────────────────────────────────────────────────────

def test_wear_streak_today_counts_only_after_6_hours_and_a_gap_ends_it():
    today = date(2026, 11, 20)
    rows = [(today, 100, 359)] + [(today - timedelta(days=k), 1000, 1400) for k in range(1, 5)] + \
           [(today - timedelta(days=5), 0, 0), (today - timedelta(days=6), 900, 1400)]
    assert ps.wear_streak(rows, today) == {'days': 4, 'as_of': '2026-11-19'}
    rows[0] = (today, 100, 360)
    assert ps.wear_streak(rows, today) == {'days': 5, 'as_of': '2026-11-20'}
    assert ps.wear_streak([r for r in rows if r[0] != today - timedelta(days=2)], today) == {'days': 2, 'as_of': '2026-11-20'}
    assert ps.wear_streak([(today, 0, 0), (today - timedelta(days=1), 0, 0)], today) is None
    assert ps.wear_streak([], today) is None


def test_steps_goal_the_streak_runs_back_from_the_day_today_counting_once_met():
    """pulse metric.test.ts: four met days before a short today; then today meets the target."""
    today = date(2026, 11, 20)
    steps = {today - timedelta(days=k): (ps.STEP_TARGET + 500 if k <= 4 else 1000) for k in range(1, 41)}
    steps[today] = 200
    g = ps.steps_goal(steps, today, True)
    assert (g['streak'], g['met'], g['days'], g['target']) == (4, 4, 30, 7000)
    assert g['longest'] >= 4
    steps[today] = ps.STEP_TARGET
    assert ps.steps_goal(steps, today, True)['streak'] == 5
    # A past day that missed the target has no current streak.
    assert ps.steps_goal(steps, today - timedelta(days=5), False)['streak'] == 0


def test_js_round_rounds_half_up():
    assert ps.js_round(0.125, 2) == 0.13 and ps.js_round(2.5) == 3 and ps.js_round(-2.5) == -2
