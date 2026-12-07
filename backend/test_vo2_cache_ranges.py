from datetime import date

from health_reader import _day_filter
from pg_source import parse_filter


def test_vo2_date_range_is_parsed():
    expression = _day_filter('daily_vo2_max.date', date(2026, 10, 1), date(2026, 10, 7))
    field, lower, upper = parse_filter(expression)
    assert field == 'daily_vo2_max.date' and lower < upper
