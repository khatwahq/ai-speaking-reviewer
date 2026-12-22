from datetime import date

import pytest

from speaking_reviewer.cycle import cycle_start


@pytest.mark.parametrize(
    ("today", "day", "expected"),
    [
        (date(2026, 12, 22), 1, date(2026, 12, 1)),
        (date(2026, 12, 22), 22, date(2026, 12, 22)),
        (date(2026, 12, 21), 22, date(2026, 11, 22)),
        (date(2027, 1, 5), 20, date(2026, 12, 20)),
        (date(2027, 3, 1), 28, date(2027, 2, 28)),
        # day 31 renews on the last day of shorter months: 31 Jan -> 28 Feb -> 31 Mar (2027), 29 Feb in a leap year
        (date(2027, 1, 31), 31, date(2027, 1, 31)),
        (date(2027, 2, 27), 31, date(2027, 1, 31)),
        (date(2027, 2, 28), 31, date(2027, 2, 28)),
        (date(2027, 3, 30), 31, date(2027, 2, 28)),
        (date(2027, 3, 31), 31, date(2027, 3, 31)),
        (date(2028, 2, 28), 31, date(2028, 1, 31)),
        (date(2028, 2, 29), 31, date(2028, 2, 29)),
        (date(2027, 5, 1), 30, date(2027, 4, 30)),
        (date(2027, 4, 30), 30, date(2027, 4, 30)),
        (date(2027, 1, 15), 29, date(2026, 12, 29)),
    ],
)
def test_cycle_start(today, day, expected):
    assert cycle_start(today, day) == expected


@pytest.mark.parametrize("day", [0, 32])
def test_cycle_day_bounds(day):
    with pytest.raises(ValueError, match="cycle_day"):
        cycle_start(date(2026, 1, 1), day)
