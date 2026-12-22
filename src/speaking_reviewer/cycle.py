from calendar import monthrange
from datetime import date


def _in_month(year: int, month: int, day: int) -> date:
    """`day` in that month, clamped to the month's last day (31 -> 30, or 28/29 in February)."""
    return date(year, month, min(day, monthrange(year, month)[1]))


def cycle_start(today: date, cycle_day: int) -> date:
    """First day of the billing cycle containing `today`.

    The cycle starts on the client's activation day (1-31). In a month without that day it starts on the last day
    of the month, so 31 Jan -> 28/29 Feb -> 31 Mar.
    """
    if not 1 <= cycle_day <= 31:
        raise ValueError("cycle_day must be 1-31")
    this_month = _in_month(today.year, today.month, cycle_day)
    if today >= this_month:
        return this_month
    year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    return _in_month(year, month, cycle_day)
