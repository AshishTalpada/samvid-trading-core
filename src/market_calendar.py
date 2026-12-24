"""Shared regular-session calendar for US equities.

This covers scheduled NYSE full-day and early closures without a
network dependency. Unscheduled closures still need an operational override.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from zoneinfo import ZoneInfo

_FULL_DAY_OVERRIDE_ENV = "SOVEREIGN_US_EQUITY_CLOSED_DATES"
_OPEN_OVERRIDE_ENV = "SOVEREIGN_US_EQUITY_OPEN_DATES"


def _parse_override_dates(env_name: str) -> set[date]:
    raw = os.environ.get(env_name, "")
    dates: set[date] = set()
    for item in raw.replace(";", ",").split(","):
        value = item.strip()
        if not value:
            continue
        try:
            dates.add(date.fromisoformat(value))
        except ValueError:
            continue
    return dates


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    day = date(year, month, 1)
    offset = (weekday - day.weekday()) % 7
    return day + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        day = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        day = date(year, month + 1, 1) - timedelta(days=1)
    return day - timedelta(days=(day.weekday() - weekday) % 7)


def _observed_fixed(month: int, day: int, year: int) -> date:
    actual = date(year, month, day)
    if actual.weekday() == 5:
        return actual - timedelta(days=1)
    if actual.weekday() == 6:
        return actual + timedelta(days=1)
    return actual


def _good_friday(year: int) -> date:
    # Anonymous Gregorian computus for Easter Sunday, then subtract two days.
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    easter_month = (h + l - 7 * m + 114) // 31
    easter_day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, easter_month, easter_day) - timedelta(days=2)


def us_equity_full_day_holidays(year: int) -> set[date]:
    """Return deterministic full-day NYSE/Nasdaq holidays for a calendar year."""
    holidays = {
        _observed_fixed(1, 1, year),
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Washington's Birthday / Presidents Day
        _good_friday(year),
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed_fixed(7, 4, year),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed_fixed(12, 25, year),
    }
    if year >= 2022:
        holidays.add(_observed_fixed(6, 19, year))  # Juneteenth

    # NYSE does not observe a Saturday New Year's Day on the prior Friday.
    return {holiday for holiday in holidays if holiday.year == year}


def is_us_equity_holiday(day: date) -> bool:
    if day in _parse_override_dates(_OPEN_OVERRIDE_ENV):
        return False
    if day in _parse_override_dates(_FULL_DAY_OVERRIDE_ENV):
        return True
    return day in us_equity_full_day_holidays(day.year)


def regular_close_et(day: date) -> dt_time:
    """Closing time on a trading day per https://www.nyse.com/trade/hours-calendars."""
    thanksgiving = _nth_weekday(day.year, 11, 3, 4)
    if day == thanksgiving + timedelta(days=1) or (day.month, day.day) in {(7, 3), (12, 24)}:
        return dt_time(13)
    return dt_time(16)


def in_closing_window(now: datetime) -> bool:
    """Return True during the final five minutes of a regular session."""
    local = now.astimezone(ZoneInfo("America/New_York"))
    close = datetime.combine(local.date(), regular_close_et(local.date()), tzinfo=local.tzinfo)
    return close - timedelta(minutes=5) <= local < close and is_us_equity_market_open(local)


def is_us_equity_market_open(now: datetime | None = None) -> bool:
    return bool(us_equity_session_status(now)["is_open"])


def us_equity_session_status(now: datetime | None = None) -> dict[str, str | bool]:
    """Return a compact operator-facing regular-session status."""
    try:
        et_tz = ZoneInfo("America/New_York")
        now_et = now.astimezone(et_tz) if now else datetime.now(et_tz)
        day = now_et.date()
        if now_et.weekday() >= 5:
            reason = "weekend"
            is_open = False
        elif is_us_equity_holiday(day):
            reason = "full-day exchange holiday"
            is_open = False
        elif now_et.time() < dt_time(9, 30):
            reason = "pre-market"
            is_open = False
        elif now_et.time() >= regular_close_et(day):
            reason = "after-hours"
            is_open = False
        else:
            reason = "regular session"
            is_open = True
        return {
            "market": "US_EQUITY",
            "timezone": "America/New_York",
            "date": day.isoformat(),
            "time": now_et.strftime("%H:%M:%S"),
            "is_open": is_open,
            "reason": reason,
        }
    except Exception as exc:
        return {
            "market": "US_EQUITY",
            "timezone": "America/New_York",
            "date": "",
            "time": "",
            "is_open": False,
            "reason": f"calendar error: {exc.__class__.__name__}",
        }
