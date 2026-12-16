from datetime import date

import pytest
from conftest import nz

from hitaco.tacotime import next_reset, taco_day


def test_rollover_is_6am_not_midnight():
    assert taco_day(nz(2026, 6, 10, 5, 59, 59)) == date(2026, 6, 9)
    assert taco_day(nz(2026, 6, 10, 6, 0)) == date(2026, 6, 10)
    assert taco_day(nz(2026, 6, 11, 0, 30)) == date(2026, 6, 10)


# NZ daylight saving starts 27 Sep 2026 and ends 4 Apr 2027.
@pytest.mark.parametrize(("year", "month", "day"), [(2026, 9, 27), (2027, 4, 4)])
def test_rollover_stays_at_6am_across_dst(year, month, day):
    assert taco_day(nz(year, month, day, 5, 59)) == date(year, month, day - 1)
    assert taco_day(nz(year, month, day, 6, 0)) == date(year, month, day)
    assert next_reset(nz(year, month, day, 5, 0)) == nz(year, month, day, 6, 0)
    assert next_reset(nz(year, month, day, 6, 0)) == nz(year, month, day + 1, 6, 0)
