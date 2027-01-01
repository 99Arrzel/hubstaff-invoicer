"""Billing period arithmetic. Period edges decide what a client gets billed for,
so the boundaries are pinned down explicitly here.
"""

from __future__ import annotations

import datetime as dt
from itertools import pairwise

import pytest

from invoicer import periods
from invoicer.periods import Period

MARCH = dt.date(2026, 3, 15)


def test_monthly_closed_period_is_previous_calendar_month():
    result = periods.closed_periods("monthly", MARCH, limit=1)[0]
    assert result == Period(dt.date(2026, 2, 1), dt.date(2026, 2, 28))


def test_monthly_handles_leap_february():
    result = periods.closed_periods("monthly", dt.date(2024, 3, 1), limit=1)[0]
    assert result.end == dt.date(2024, 2, 29)


def test_monthly_walks_back_across_year_boundary():
    result = periods.closed_periods("monthly", dt.date(2026, 1, 5), limit=2)
    assert result[0] == Period(dt.date(2025, 12, 1), dt.date(2025, 12, 31))
    assert result[1] == Period(dt.date(2025, 11, 1), dt.date(2025, 11, 30))


def test_weekly_period_is_monday_to_sunday():
    # 2026-03-15 is a Sunday, so the closed week is the one before it.
    result = periods.closed_periods("weekly", MARCH, limit=1)[0]
    assert result.start.isoweekday() == 1
    assert result.end.isoweekday() == 7
    assert result.end < MARCH


def test_daily_period_is_yesterday():
    result = periods.closed_periods("daily", MARCH, limit=1)[0]
    assert result == Period(dt.date(2026, 3, 14), dt.date(2026, 3, 14))


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (dt.date(2026, 3, 10), Period(dt.date(2026, 2, 16), dt.date(2026, 2, 28))),
        (dt.date(2026, 3, 20), Period(dt.date(2026, 3, 1), dt.date(2026, 3, 15))),
    ],
)
def test_semi_monthly_closed_period(today, expected):
    assert periods.closed_periods("semi_monthly", today, limit=1)[0] == expected


def test_semi_monthly_alternates_within_a_month():
    closed = periods.closed_periods("semi_monthly", dt.date(2026, 4, 2), limit=4)
    assert closed[0] == Period(dt.date(2026, 3, 16), dt.date(2026, 3, 31))
    assert closed[1] == Period(dt.date(2026, 3, 1), dt.date(2026, 3, 15))
    assert closed[2] == Period(dt.date(2026, 2, 16), dt.date(2026, 2, 28))
    assert closed[3] == Period(dt.date(2026, 2, 1), dt.date(2026, 2, 15))


@pytest.mark.parametrize("kind", ["monthly", "semi_monthly", "weekly", "daily"])
def test_every_closed_period_has_actually_ended(kind):
    """The invariant that protects against invoicing a still-open period."""
    today = dt.date(2026, 3, 15)
    for period in periods.closed_periods(kind, today, limit=12):
        assert period.end < today, f"{kind}: {period} has not closed yet"


@pytest.mark.parametrize("kind", ["monthly", "semi_monthly", "weekly", "daily"])
def test_closed_periods_are_contiguous_and_ordered(kind):
    closed = periods.closed_periods(kind, dt.date(2026, 6, 1), limit=6)
    for newer, older in pairwise(closed):
        assert older == periods.previous_period(kind, newer)
        assert older.end < newer.start


def test_unknown_period_kind_is_rejected():
    with pytest.raises(ValueError, match="unknown period kind"):
        periods.current_period("fortnightly", MARCH)


def test_send_time_is_after_the_period_closes():
    """Offset 1 means a February invoice is issued 1 March 09:00 UTC."""
    february = Period(dt.date(2026, 2, 1), dt.date(2026, 2, 28))
    when = periods.send_time_utc(february, hour=9, minute=0, offset_days=1)
    assert when == dt.datetime(2026, 3, 1, 9, 0, tzinfo=dt.timezone.utc)
    assert when.date() > february.end


def test_period_label_formats_single_and_multi_day():
    assert periods.Period(dt.date(2026, 2, 1), dt.date(2026, 2, 28)).label == "01\u201328 Feb 2026"
    assert periods.Period(dt.date(2026, 3, 4), dt.date(2026, 3, 4)).label == "04 Mar 2026"
    assert (
        periods.Period(dt.date(2026, 2, 16), dt.date(2026, 3, 15)).label
        == "16 Feb 2026 \u2013 15 Mar 2026"
    )
