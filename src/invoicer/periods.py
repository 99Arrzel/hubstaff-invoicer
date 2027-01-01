"""Billing period arithmetic, in UTC.

An invoice always covers a *closed* period. "Closed" means the period's last day
has already ended, so a monthly invoice generated on 1 March covers 1-28/29 Feb.
This module never looks at local time: Hubstaff reports in UTC and the send time
is specified in UTC, so mixing in the host timezone would shift period edges.
"""

from __future__ import annotations

import calendar
import datetime as dt
from dataclasses import dataclass

PERIOD_KINDS = ("monthly", "semi_monthly", "weekly", "daily")

# How far back the catch-up scan looks. Covers a machine being off for months
# without back-filling invoices from years ago.
DEFAULT_LOOKBACK = 6


@dataclass(frozen=True, slots=True)
class Period:
    """Inclusive date range."""

    start: dt.date
    end: dt.date

    @property
    def label(self) -> str:
        if self.start == self.end:
            return self.start.strftime("%d %b %Y")
        if (self.start.year, self.start.month) == (self.end.year, self.end.month):
            return f"{self.start.strftime('%d')}\u2013{self.end.strftime('%d %b %Y')}"
        return f"{self.start.strftime('%d %b %Y')} \u2013 {self.end.strftime('%d %b %Y')}"

    @property
    def label_long(self) -> str:
        if self.start == self.end:
            return self.start.strftime("%d %B %Y")
        if (self.start.year, self.start.month) == (self.end.year, self.end.month):
            return f"{self.start.strftime('%d')}\u2013{self.end.strftime('%d %B %Y')}"
        return f"{self.start.strftime('%d %B %Y')} \u2013 {self.end.strftime('%d %B %Y')}"

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def contains(self, day: dt.date) -> bool:
        return self.start <= day <= self.end


def _month_bounds(year: int, month: int) -> tuple[dt.date, dt.date]:
    last = calendar.monthrange(year, month)[1]
    return dt.date(year, month, 1), dt.date(year, month, last)


def _shift_month(day: dt.date, months: int) -> dt.date:
    """First day of the month `months` away from `day`'s month."""
    index = day.year * 12 + (day.month - 1) + months
    return dt.date(index // 12, index % 12 + 1, 1)


def current_period(kind: str, day: dt.date) -> Period:
    """The period that `day` falls inside. Usually still open."""
    if kind == "monthly":
        return Period(*_month_bounds(day.year, day.month))
    if kind == "weekly":
        monday = day - dt.timedelta(days=day.isoweekday() - 1)
        return Period(monday, monday + dt.timedelta(days=6))
    if kind == "semi_monthly":
        if day.day <= 15:
            return Period(day.replace(day=1), day.replace(day=15))
        first, last = _month_bounds(day.year, day.month)
        return Period(day.replace(day=16), last)
    if kind == "daily":
        return Period(day, day)
    raise ValueError(f"unknown period kind: {kind!r} (expected one of {PERIOD_KINDS})")


def previous_period(kind: str, period: Period) -> Period:
    """The period immediately before `period`."""
    if kind == "monthly":
        first = _shift_month(period.start, -1)
        return Period(first, dt.date(first.year, first.month, calendar.monthrange(first.year, first.month)[1]))
    if kind == "weekly":
        delta = dt.timedelta(days=7)
        return Period(period.start - delta, period.end - delta)
    if kind == "semi_monthly":
        if period.start.day <= 15:
            first = _shift_month(period.start, -1)
            last = dt.date(first.year, first.month, calendar.monthrange(first.year, first.month)[1])
            return Period(first.replace(day=16), last)
        return Period(period.start.replace(day=1), period.start.replace(day=15))
    if kind == "daily":
        yesterday = period.start - dt.timedelta(days=1)
        return Period(yesterday, yesterday)
    raise ValueError(f"unknown period kind: {kind!r} (expected one of {PERIOD_KINDS})")


def closed_periods(kind: str, today: dt.date, limit: int = DEFAULT_LOOKBACK) -> list[Period]:
    """Most-recently-closed period first.

    The newest entry always ends before `today`, so every returned period is safe
    to invoice.
    """
    if limit < 1:
        return []
    period = previous_period(kind, current_period(kind, today))
    out: list[Period] = []
    while len(out) < limit:
        out.append(period)
        period = previous_period(kind, period)
    return out


def send_time_utc(
    period: Period,
    *,
    hour: int = 9,
    minute: int = 0,
    offset_days: int = 0,
) -> dt.datetime:
    """When this period's invoice becomes due, as an aware UTC datetime."""
    day = period.end + dt.timedelta(days=offset_days)
    return dt.datetime.combine(day, dt.time(hour=hour, minute=minute), tzinfo=dt.timezone.utc)


def due_day_of_month(hour: int, minute: int, today: dt.date) -> dt.datetime:
    """Today's scheduled tick time, used to decide if the daily job should fire."""
    return dt.datetime.combine(today, dt.time(hour=hour, minute=minute), tzinfo=dt.timezone.utc)
