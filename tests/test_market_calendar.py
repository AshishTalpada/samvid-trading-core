from datetime import datetime
from zoneinfo import ZoneInfo

from market_calendar import (
    in_closing_window,
    is_us_equity_holiday,
    is_us_equity_market_open,
    us_equity_full_day_holidays,
    us_equity_session_status,
)


def test_memorial_day_2026_is_closed() -> None:
    day = datetime(2026, 5, 25, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    assert is_us_equity_holiday(day.date())
    assert not is_us_equity_market_open(day)


def test_normal_weekday_market_hours_are_open() -> None:
    day = datetime(2026, 5, 26, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    assert not is_us_equity_holiday(day.date())
    assert is_us_equity_market_open(day)


def test_after_hours_are_closed() -> None:
    day = datetime(2026, 5, 26, 18, 0, tzinfo=ZoneInfo("America/New_York"))
    assert not is_us_equity_market_open(day)


def test_future_year_holidays_are_generated_without_static_table() -> None:
    holidays = us_equity_full_day_holidays(2032)

    assert datetime(2032, 1, 1).date() in holidays
    assert datetime(2032, 3, 26).date() in holidays  # Good Friday
    assert datetime(2032, 5, 31).date() in holidays  # Memorial Day
    assert datetime(2032, 11, 25).date() in holidays  # Thanksgiving


def test_saturday_new_year_does_not_close_prior_friday() -> None:
    assert not is_us_equity_holiday(datetime(2027, 12, 31).date())


def test_early_close_boundaries() -> None:
    for year, month, day in [(2026, 12, 24), (2026, 11, 27), (2028, 7, 3)]:
        close = datetime(year, month, day, 13, tzinfo=ZoneInfo("America/New_York"))
        assert is_us_equity_market_open(close.replace(hour=12, minute=59))
        assert not is_us_equity_market_open(close)
        assert us_equity_session_status(close)["reason"] == "after-hours"
    assert is_us_equity_holiday(datetime(2026, 7, 3).date())


def test_manual_closed_date_override(monkeypatch) -> None:
    monkeypatch.setenv("SOVEREIGN_US_EQUITY_CLOSED_DATES", "2030-08-12")
    assert is_us_equity_holiday(datetime(2030, 8, 12).date())


def test_closing_window_tracks_session_length() -> None:
    early = datetime(2026, 12, 24, 12, 55, tzinfo=ZoneInfo("America/New_York"))
    assert in_closing_window(early)
    assert not in_closing_window(early.replace(minute=54))
    assert not in_closing_window(early.replace(hour=13, minute=0))
    assert not in_closing_window(early.replace(day=23))
    assert in_closing_window(early.replace(day=23, hour=15))
    assert not in_closing_window(early.replace(day=25, hour=15))


def test_session_status_explains_holiday() -> None:
    day = datetime(2026, 5, 25, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    status = us_equity_session_status(day)

    assert status["is_open"] is False
    assert status["reason"] == "full-day exchange holiday"
    assert status["date"] == "2026-05-25"
