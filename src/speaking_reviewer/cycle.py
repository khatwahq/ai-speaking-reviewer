from datetime import date


def cycle_start(today: date, cycle_day: int) -> date:
    """First day of the billing cycle containing `today`. cycle_day is 1-28, so every month has that day."""
    if not 1 <= cycle_day <= 28:
        raise ValueError("cycle_day must be 1-28")
    if today.day >= cycle_day:
        return today.replace(day=cycle_day)
    year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    return date(year, month, cycle_day)
