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
    ],
)
def test_cycle_start(today, day, expected):
    assert cycle_start(today, day) == expected


@pytest.mark.parametrize("day", [0, 29])
def test_cycle_day_bounds(day):
    with pytest.raises(ValueError, match="cycle_day"):
        cycle_start(date(2026, 1, 1), day)
