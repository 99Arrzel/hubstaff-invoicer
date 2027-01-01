"""Money arithmetic. An invoice that does not reconcile to the cent is a support
ticket, so rounding behaviour is pinned down here.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from invoicer import money


def test_line_amount_is_exact_for_whole_hours():
    # 85.00/hr for 63.75h
    assert money.line_amount_minor(8500, 63 * 3600 + 45 * 60) == 541_875


def test_line_amount_rounds_half_up_once():
    # 1 cent/hr for 1800s = 0.5 cents -> 1 cent, and 1799s -> 0 cents.
    assert money.line_amount_minor(1, 1800) == 1
    assert money.line_amount_minor(1, 1799) == 0
    assert money.line_amount_minor(1, 5400) == 2  # 1.5 -> 2


def test_line_amount_never_rounds_each_day_separately():
    """Three 20-minute blocks at 1 cent/hr sum to 1 cent, not 3."""
    per_block = [money.line_amount_minor(1, 1200) for _ in range(3)]
    assert sum(per_block) == 0
    assert money.line_amount_minor(1, 3600) == 1


def test_line_amount_of_nothing_is_zero():
    assert money.line_amount_minor(8500, 0) == 0
    assert money.line_amount_minor(0, 3600) == 0


def test_hours_from_seconds_rounds_for_display():
    assert money.format_hours(5400) == "1.50"
    assert money.format_hours(63 * 3600 + 45 * 60) == "63.75"
    assert money.format_hours(0) == "0.00"


def test_hm_duration_is_clock_style():
    assert money.format_hm(5400) == "1h 30m"
    assert money.format_hm(7200) == "2h"
    assert money.format_hm(90) == "1m"
    assert money.format_hm(0) == "0m"


def test_minor_round_trip_preserves_value():
    for raw in ("0.00", "0.01", "1234.56", "99999.99"):
        assert money.format_money(money.from_minor(money.to_minor(Decimal(raw)))) == money.format_money(
            Decimal(raw)
        )


def test_zero_decimal_currency_has_no_cents():
    # JPY has no minor unit: 1234 yen is 1234 minor units, printed without decimals.
    assert money.minor_scale("JPY") == 1
    assert money.to_minor(Decimal("1234"), "JPY") == 1234
    assert money.format_money(Decimal("1234"), "JPY") == "\u00a51,234"


def test_format_money_groups_thousands_and_handles_negatives():
    assert money.format_money(Decimal("1234.5"), "USD") == "$1,234.50"
    assert money.format_money(Decimal("-5"), "USD") == "-$5.00"
    assert money.format_money(Decimal("0"), "EUR") == "\u20ac0.00"


def test_unknown_currency_falls_back_to_iso_code():
    assert money.format_money(Decimal("10"), "XYZ") == "XYZ 10.00"


def test_symbol_the_core_fonts_cannot_encode_falls_back_to_the_iso_code():
    """fpdf2 encodes built-in-font text as latin-1, so the guard must be latin-1.

    The rupee sign is outside it, and so is the euro sign: both would raise from
    inside fpdf2 if they reached the renderer, so neither reaches it.
    """
    assert money.format_money(Decimal("10"), "INR") == "\u20b910.00"
    assert money.format_money(Decimal("10"), "INR", unicode_ok=False) == "INR 10.00"
    assert money.format_money(Decimal("10"), "EUR", unicode_ok=False) == "EUR 10.00"
    # Pound and yen are inside latin-1, so they survive the fallback.
    assert money.format_money(Decimal("10"), "GBP", unicode_ok=False) == "\u00a310.00"
    assert money.format_money(Decimal("10"), "JPY", unicode_ok=False) == "\u00a510"


def test_amount_words_covers_cents_and_scale():
    assert money.amount_words(Decimal("0"), "USD") == "zero USD"
    assert money.amount_words(Decimal("17.5"), "USD") == "seventeen USD and 50/100"
    assert money.amount_words(Decimal("1234.56"), "USD") == (
        "one thousand two hundred thirty-four USD and 56/100"
    )
    assert money.amount_words(Decimal("1000000"), "USD") == "one million USD"
    assert money.amount_words(Decimal("-5"), "USD") == "minus five USD"


@pytest.mark.parametrize("bad", [None, "", "not a number"])
def test_to_decimal_falls_back_instead_of_raising(bad):
    assert money.to_decimal(bad) == Decimal("0")
