"""Health Age (Google's Coachable Health Age): the verified spec cases (docs/plans/health-age-cha-spec.md), the
weekly window and valid-week rule, and our pace estimate."""
from datetime import date, timedelta

import pytest

import health_age as ha

# Spec "Unit-test cases": (RHR, steps, sleep h, AZM per week) -> Delta in years. Case 10 is uncapped (Eq. 3).
SPEC = [
    ((60, 8000, 7.5, 100), 0.000),
    ((65, 8000, 7.5, 100), 0.272),
    ((80, 12000, 7.5, 500), -2.011),
    ((60, 8000, 5, 100), 1.603),
    ((60, 8000, 10.5, 100), 3.859),
    ((60, 4000, 7.5, 100), 2.441),
    ((60, 8000, 7.5, 330), -2.140),
    ((60, 8000, 7.5, 459), -2.530),
    ((75, 6000, 5, 60), 3.735),
    ((100, 8000, 7.5, 100), 2.751),
]


@pytest.mark.parametrize('inputs, expected', SPEC)
def test_spec_core_cases(inputs, expected):
    assert ha.core_delta(*inputs) == pytest.approx(expected, abs=5e-4)


def test_rhr_above_90_continues_linearly_not_capped():
    capped = ha.years(ha.W_RHR, ha.ln_hr_rhr(90))
    assert capped == pytest.approx(2.015, abs=5e-4)
    assert ha.years(ha.W_RHR, ha.ln_hr_rhr(100)) > capped


def test_optional_domain_cases():
    assert ha.years(1, ha.ln_hr_sleep_regularity(75)) == pytest.approx(2.836, abs=5e-4)
    assert ha.years(1, ha.ln_hr_sleep_regularity(150)) == pytest.approx(7.467, abs=5e-4)
    assert ha.years(1, ha.ln_hr_sleep_regularity(120)) == pytest.approx(7.467, abs=5e-4)  # capped at 120
    assert ha.years(1, ha.ln_hr_vo2(48.44, 40, False, 180)) == pytest.approx(-2.557, abs=5e-4)
    assert ha.health_age(20, -5) == 18.0


def test_paper_anchors():
    assert ha.years(ha.W_STEPS, ha.ln_hr_steps(20000)) == pytest.approx(-0.61, abs=5e-3)
    assert ha.years(ha.W_AZM, ha.ln_hr_azm(900)) == pytest.approx(-2.68, abs=5e-3)
    assert ha.years(1, ha.ln_hr_sleep_regularity(30)) == 0


SUNDAY = date(2026, 12, 6)


def full_day(d, **kw):
    values = dict(steps=8000, sleep_min=450, rhr=60, azm=100 / 7, midpoint_min=900)
    values.update(kw)
    return ha.DayInput(d, **values)


def test_window_is_the_90_days_ending_the_saturday_before():
    assert ha.last_sunday(date(2026, 12, 7)) == SUNDAY
    assert ha.last_sunday(SUNDAY) == SUNDAY
    start, end = ha.window(SUNDAY)
    assert end == date(2026, 12, 5) and (end - start).days == 89
    weeks = ha.weeks(SUNDAY)
    assert len(weeks) == 13 and weeks[0] == (date(2026, 11, 29), end)
    assert all(r.weekday() == 5 for _, r in weeks) and weeks[-1][0] == start  # the oldest block has 6 days
    assert sum((r - l).days + 1 for l, r in weeks) == 90


def test_valid_week_needs_two_complete_days_and_five_valid_weeks():
    start, _ = ha.window(SUNDAY)
    # Two complete days in each of the newest four weeks; one complete day in the fifth.
    days = {}
    for left, _ in ha.weeks(SUNDAY)[:4]:
        days[left] = full_day(left)
        days[left + timedelta(days=1)] = full_day(left + timedelta(days=1))
    fifth = ha.weeks(SUNDAY)[4][0]
    days[fifth] = full_day(fifth)
    days[fifth + timedelta(days=1)] = full_day(fifth + timedelta(days=1), rhr=None)  # incomplete: no resting HR
    snap = ha.evaluate(days, SUNDAY)
    assert snap['state'] == 'building' and snap['valid_weeks'] == 4 and snap['delta_years'] is None
    assert ha.ready_estimate(snap) == '2026-12-13'
    days[fifth + timedelta(days=1)] = full_day(fifth + timedelta(days=1))
    snap = ha.evaluate(days, SUNDAY)
    assert snap['state'] == 'ready' and snap['valid_weeks'] == 5 and snap['complete_days'] == 10
    assert snap['delta_years'] == pytest.approx(0.0, abs=1e-9)  # spec case 1 inputs
    assert ha.ready_estimate(snap) is None


def every_day(sunday=SUNDAY, **kw):
    start, end = ha.window(sunday)
    return {start + timedelta(days=i): full_day(start + timedelta(days=i), **kw) for i in range(90)}


def test_inputs_are_means_and_contributions_sum_to_delta():
    days = every_day(rhr=75, steps=6000, sleep_min=300, azm=60 / 7)
    snap = ha.evaluate(days, SUNDAY)
    core = {d['key']: d for d in snap['domains'] if d['core']}
    assert core['rhr']['value'] == 75 and core['steps']['value'] == 6000 and core['sleep']['value'] == 5
    assert core['azm']['value'] == pytest.approx(60) and core['azm']['source'] == 'active_zone_minutes'
    assert sum(d['years'] for d in core.values()) == pytest.approx(3.735, abs=5e-4)  # spec case 9
    regularity = next(d for d in snap['domains'] if d['key'] == 'sleep_regularity')
    assert regularity['included'] and regularity['value'] == 0 and regularity['years'] == 0
    assert snap['delta_years'] == pytest.approx(3.735, abs=5e-4)
    vo2 = next(d for d in snap['domains'] if d['key'] == 'vo2')
    assert not vo2['included'] and vo2['years'] is None and 'sex and weight' in vo2['note']


def test_missing_core_domain_gives_no_result():
    days = every_day(azm=None)
    snap = ha.evaluate(days, SUNDAY)
    assert snap['state'] == 'building' and snap['missing'] == ['azm'] and snap['delta_years'] is None
    assert ha.ready_estimate(snap) is None


def test_azm_falls_back_to_heart_rate_zone_minutes_only_when_absent():
    days = every_day(azm=None, zone_min=330 / 7)
    snap = ha.evaluate(days, SUNDAY)
    azm = next(d for d in snap['domains'] if d['key'] == 'azm')
    assert snap['state'] == 'ready' and azm['source'] == 'heart_rate_zones' and azm['years'] == pytest.approx(-2.140, abs=5e-4)
    days = every_day(azm=100 / 7, zone_min=330 / 7)
    assert next(d for d in ha.evaluate(days, SUNDAY)['domains'] if d['key'] == 'azm')['source'] == 'active_zone_minutes'


def test_sleep_regularity_needs_14_nights_and_uses_the_midpoint_sd():
    days = every_day()
    for i, d in enumerate(sorted(days)):
        days[d] = full_day(d, midpoint_min=None if i >= 13 else 900 + (75 if i % 2 else -75))
    regularity = next(x for x in ha.evaluate(days, SUNDAY)['domains'] if x['key'] == 'sleep_regularity')
    assert not regularity['included'] and '13 so far' in regularity['note']
    days = every_day()
    for i, d in enumerate(sorted(days)):
        days[d] = full_day(d, midpoint_min=900 + (300 if i % 2 else -300))
    regularity = next(x for x in ha.evaluate(days, SUNDAY)['domains'] if x['key'] == 'sleep_regularity')
    assert regularity['included'] and regularity['value'] == 120
    assert regularity['years'] == pytest.approx(7.467, abs=5e-4)


def test_pace_is_our_slope_estimate_and_needs_13_snapshots():
    sundays = ha.history_sundays(SUNDAY)
    flat = [(s, -1.0) for s in sundays]
    assert ha.pace(flat[:12])['state'] == 'building' and ha.pace(flat[:12])['value'] is None
    assert ha.pace(flat)['value'] == pytest.approx(1.0)
    # Delta falling half a year over half a year: Health Age stands still, pace 0.
    falling = [(s, -(s - sundays[0]).days / ha.DAYS_PER_YEAR) for s in sundays]
    assert ha.pace(falling)['value'] == pytest.approx(0.0, abs=1e-6)
    steep = [(s, 10 * (s - sundays[0]).days / ha.DAYS_PER_YEAR) for s in sundays]
    assert ha.pace(steep)['value'] == ha.PACE_RANGE[1]


def test_present_applies_age_on_each_sunday_and_counts_to_next_update():
    snapshots = ha.evaluate_range(every_day(), [SUNDAY])
    birth = date(1990, 12, 6)
    out = ha.present(snapshots, SUNDAY, date(2026, 12, 7), birth, is_mock=False, finalized={SUNDAY})
    assert out['state'] == 'ready' and out['chronological_age'] == pytest.approx(36, abs=0.01)
    assert out['health_age'] == pytest.approx(out['chronological_age'] + out['delta_years'])
    assert out['next_update'] == '2026-12-13' and out['next_update_in_days'] == 6 and out['finalized']
    assert out['pace']['label'] == 'Ojas estimate' and out['pace']['state'] == 'building'
    no_birth = ha.present(snapshots, SUNDAY, SUNDAY, None, is_mock=False)
    assert no_birth['needs_birth_date'] and no_birth['health_age'] is None and no_birth['delta_years'] is not None
    assert no_birth['next_update_in_days'] == 7


def test_demo_is_synthetic_and_ready():
    out = ha.demo_response(date(2026, 12, 7), 40)
    assert out['is_mock'] and out['state'] == 'ready' and len(out['history']) == 26
    assert out['chronological_age'] == pytest.approx(40.3, abs=0.05)
    assert out['pace']['state'] == 'ready'
    assert ha.demo_response(date(2026, 12, 7), 40) == out  # calendar-seeded


def test_present_shows_an_earlier_loaded_sunday_for_the_week_switcher():
    latest = ha.demo_response(date(2026, 12, 7), 40)
    earlier = date.fromisoformat(latest['history'][-3]['date'])
    out = ha.demo_response(date(2026, 12, 7), 40, earlier)
    assert out['as_of'] == earlier.isoformat() and out['latest'] == latest['as_of'] == latest['latest']
    assert out['history'] == latest['history'][:-2]  # the Sundays up to the one shown
    assert out['health_age'] == latest['history'][-3]['health_age']
    assert out['next_update'] == latest['next_update']  # the next update is still the coming Sunday
    # Pace over the Sundays up to the one shown.
    points = [(date.fromisoformat(h['date']), h['delta_years']) for h in out['history'] if h['delta_years'] is not None]
    assert out['pace']['value'] == ha.pace(points)['value']
    # A day that is not one of the loaded Sundays, or one after the latest, falls back to the latest.
    assert ha.demo_response(date(2026, 12, 7), 40, earlier + timedelta(days=1)) == latest
    assert ha.demo_response(date(2026, 12, 7), 40, date(2027, 1, 3)) == latest
