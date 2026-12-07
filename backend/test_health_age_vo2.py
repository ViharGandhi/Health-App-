"""Health Age's optional VO2 max domain (health_age_weeks.evaluate_weeks): on only with the body profile's sex and
weight and a birth date, from Fitbit's daily VO2 max estimate, recorded in the finalized rows' params."""
import pytest

import health_age_weeks as weeks
import user_profile
from test_health_age_weeks import MONDAY, SUNDAY, mark_synced, new_user, store_history


def vo2_domain(snapshot):
    return next(d for d in snapshot['domains'] if d['key'] == 'vo2')


def test_no_vo2_domain_without_sex_and_weight(pg):
    user = new_user(pg)
    user_profile.save_profile(pg, user, '1986-06-01', birth_date='1986-06-01', timezone_name='Europe/Berlin')
    store_history(pg, user)
    pg.execute('UPDATE daily_metrics SET vo2max_daily = 48.44 WHERE user_id = %s', (user,))
    user_profile.save_body(pg, user, 'male', None)  # weight missing
    mark_synced(pg, user)
    snapshots, *_ = weeks.load(pg, user, MONDAY)
    assert not vo2_domain(snapshots[SUNDAY])['included']
    assert snapshots[SUNDAY]['delta_years'] == pytest.approx(0, abs=1e-9)
    params = pg.execute('SELECT params FROM health_age_weeks WHERE user_id = %s AND week = %s', (user, SUNDAY)).fetchone()[0]
    assert 'vo2' not in params


def test_vo2_domain_matches_the_spec_vector_with_sex_weight_and_birth_date(pg):
    user = new_user(pg)
    user_profile.save_profile(pg, user, '1986-06-01', birth_date='1986-06-01', timezone_name='Europe/Berlin')  # 40
    store_history(pg, user)  # core domains at their zero points (Delta 0)
    pg.execute('UPDATE daily_metrics SET vo2max_daily = 48.44 WHERE user_id = %s', (user,))
    user_profile.save_body(pg, user, 'male', 180 / weeks.LB_PER_KG)
    mark_synced(pg, user)
    snapshots, *_ = weeks.load(pg, user, MONDAY)
    vo2 = vo2_domain(snapshots[SUNDAY])
    assert vo2['included'] and vo2['source'] == 'fitbit_estimate' and vo2['value'] == pytest.approx(48.44)
    assert snapshots[SUNDAY]['delta_years'] == pytest.approx(-2.557, abs=5e-3)  # spec: VO2 48.44, 40, male, 180 lb
    params = pg.execute('SELECT params FROM health_age_weeks WHERE user_id = %s AND week = %s', (user, SUNDAY)).fetchone()[0]
    assert params['vo2']['source'] == 'fitbit_daily_estimate' and params['vo2']['sex'] == 'male'


def test_vo2_domain_notes_a_window_without_estimates(pg):
    user = new_user(pg)
    user_profile.save_profile(pg, user, '1986-06-01', birth_date='1986-06-01', timezone_name='Europe/Berlin')
    store_history(pg, user)
    user_profile.save_body(pg, user, 'female', 60)
    snapshots, *_ = weeks.load(pg, user, MONDAY)
    vo2 = vo2_domain(snapshots[SUNDAY])
    assert not vo2['included'] and vo2['note'] == 'Not included: no Fitbit VO2 max estimate in the window'


def test_vo2_note_asks_for_the_birth_date_when_only_that_is_missing(pg):
    user = new_user(pg)
    store_history(pg, user)
    user_profile.save_body(pg, user, 'male', 80)
    snapshots, *_ = weeks.load(pg, user, MONDAY)
    assert vo2_domain(snapshots[SUNDAY])['note'] == 'Not included: needs your date of birth'


def test_stored_weeks_are_not_recomputed_when_sex_and_weight_are_added_later(pg):
    # Finalize-once: weeks stored before the body profile keep no VO2 domain; only weeks stored afterwards gain it.
    user = new_user(pg)
    user_profile.save_profile(pg, user, '1986-06-01', birth_date='1986-06-01', timezone_name='Europe/Berlin')
    store_history(pg, user)
    pg.execute('UPDATE daily_metrics SET vo2max_daily = 48.44 WHERE user_id = %s', (user,))
    mark_synced(pg, user)
    weeks.load(pg, user, MONDAY)  # all 26 Sundays stored without VO2
    user_profile.save_body(pg, user, 'male', 180 / weeks.LB_PER_KG)
    snapshots, *_ = weeks.load(pg, user, MONDAY)
    assert not vo2_domain(snapshots[SUNDAY])['included']
    assert snapshots[SUNDAY]['delta_years'] == pytest.approx(0, abs=1e-9)
