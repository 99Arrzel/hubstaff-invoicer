"""Decimal money helpers.

All monetary math is Decimal, never float. Floats cannot represent 0.1 exactly,
and an invoice total must reconcile to the cent against what the client is billed.

Storage convention: every monetary column in the database holds *minor units*
as an integer (cents for USD, whole yen for JPY). Conversion happens here.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENTS = Decimal("0.01")

# Symbols for the currencies a freelancer realistically bills in. Unknown codes
# fall back to the ISO code itself, which is never wrong, only less pretty.
_SYMBOLS: dict[str, str] = {
    "USD": "$",
    "EUR": "\u20ac",
    "GBP": "\u00a3",
    "CAD": "CA$",
    "AUD": "A$",
    "NZD": "NZ$",
    "CHF": "CHF ",
    "SEK": "kr ",
    "NOK": "kr ",
    "DKK": "kr ",
    "PLN": "z\u0142",
    "CZK": "K\u010d",
    "INR": "\u20b9",
    "JPY": "\u00a5",
    "CNY": "\u00a5",
    "SGD": "S$",
    "HKD": "HK$",
    "ZAR": "R ",
    "BRL": "R$",
    "MXN": "MX$",
    "ARS": "AR$",
    "COP": "CO$",
    "CLP": "CL$",
    "PEN": "S/",
    "AED": "AED ",
    "ILS": "\u20aa",
    "TRY": "\u20ba",
    "KRW": "\u20a9",
    "PHP": "\u20b1",
    "IDR": "Rp ",
    "MYR": "RM ",
    "THB": "\u0e3f",
    "VND": "\u20ab",
    "NGN": "\u20a6",
    "KES": "KSh ",
    "UAH": "\u20b4",
}

# Currencies with no minor unit. Rounding these to 2dp would print "¥1234.00",
# which is wrong on a real invoice.
ZERO_DECIMAL = frozenset({"JPY", "KRW", "VND", "CLP", "ISK", "HUF"})

HOURS_IN_SECONDS = 3600


def minor_scale(currency: str = "USD") -> int:
    """How many minor units make one major unit."""
    return 1 if (currency or "USD").upper() in ZERO_DECIMAL else 100


def from_minor(minor: int, currency: str = "USD") -> Decimal:
    return Decimal(int(minor)) / minor_scale(currency)


def to_minor(amount: Decimal, currency: str = "USD") -> int:
    scaled = amount * minor_scale(currency)
    return int(scaled.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_decimal(value: object, *, default: Decimal = Decimal("0")) -> Decimal:
    """Coerce a DB/JSON/form value to Decimal without float drift.

    Floats are routed through their repr so 0.1 stays 0.1 rather than
    0.1000000000000055511151231257827.
    """
    if value is None or value == "":
        return default
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return default


def quantize(amount: Decimal, currency: str = "USD") -> Decimal:
    """Round to the currency's minor unit, half-up (commercial rounding)."""
    if (currency or "USD").upper() in ZERO_DECIMAL:
        return amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return amount.quantize(CENTS, rounding=ROUND_HALF_UP)


def hours_from_seconds(seconds: int, *, places: Decimal | None = None) -> Decimal:
    """Tracked seconds as decimal hours, rounded for display or billing."""
    hours = Decimal(int(seconds)) / HOURS_IN_SECONDS
    return hours.quantize(places or CENTS, rounding=ROUND_HALF_UP)


def format_hours(seconds: int) -> str:
    """Decimal hours for invoice display: 5400 -> '1.50'."""
    return f"{hours_from_seconds(seconds):.2f}"


def format_hm(seconds: int) -> str:
    """Clock-style duration for the UI: 5400 -> '1h 30m'."""
    total_minutes = int(seconds) // 60
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


def line_amount_minor(rate_minor: int, seconds: int) -> int:
    """Charge for tracked time at an hourly rate.

    Multiplies before dividing so the result is exact integer arithmetic with a
    single half-up rounding at the very end. Rounding per-day and then summing
    would drift from the client's own calculation.
    """
    if seconds <= 0:
        return 0
    numerator = rate_minor * int(seconds)
    return (numerator * 2 + HOURS_IN_SECONDS) // (2 * HOURS_IN_SECONDS)


def format_money(amount: Decimal, currency: str = "USD", *, unicode_ok: bool = True) -> str:
    """Human-readable amount, e.g. 1234.5 USD -> '$1,234.50'.

    ``unicode_ok=False`` forces ISO-code prefixes for symbols outside cp1252.
    The PDF renderer needs this when it cannot find a Unicode font: the built-in
    PDF fonts simply cannot draw ``\u20b9`` and would raise mid-render.
    """
    code = (currency or "USD").upper()
    rounded = quantize(amount, code)
    places = 0 if code in ZERO_DECIMAL else 2
    body = f"{rounded:,.{places}f}"
    symbol = _symbol_for(code, unicode_ok=unicode_ok)
    if rounded < 0:
        return f"-{symbol}{body.lstrip('-')}"
    return f"{symbol}{body}"


def format_minor(minor: int, currency: str = "USD", *, unicode_ok: bool = True) -> str:
    return format_money(from_minor(minor, currency), currency, unicode_ok=unicode_ok)


def _symbol_for(code: str, *, unicode_ok: bool) -> str:
    symbol = _SYMBOLS.get(code)
    if symbol is None:
        return f"{code} "
    if unicode_ok or _latin1_ok(symbol):
        return symbol
    return f"{code} "


def _latin1_ok(text: str) -> bool:
    """Latin-1 is what fpdf2 encodes built-in-font text with.

    cp1252 would accept the euro sign, which fpdf2 then fails to encode, so the
    narrower check is the correct one here.
    """
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def amount_words(amount: Decimal, currency: str = "USD") -> str:
    """Amount in words for the invoice footer. Some clients require it."""
    code = (currency or "USD").upper()
    rounded = quantize(amount, code)
    negative = rounded < 0
    absolute = abs(rounded)

    if code in ZERO_DECIMAL:
        whole, cents = int(absolute), 0
    else:
        total_cents = int((absolute * 100).to_integral_value(rounding=ROUND_HALF_UP))
        whole, cents = divmod(total_cents, 100)

    text = f"{_words(whole)} {code}"
    if cents:
        # Conventional invoice wording uses digits for the fractional part:
        # "one thousand and 56/100", not "and fifty-six/100".
        text += f" and {cents:02d}/100"
    return f"minus {text}" if negative else text


def _words(n: int) -> str:
    if n == 0:
        return "zero"

    ones = [
        "", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
        "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
        "seventeen", "eighteen", "nineteen",
    ]
    tens = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
    scales = [(10**9, "billion"), (10**6, "million"), (10**3, "thousand")]

    parts: list[str] = []
    remainder = n
    for value, label in scales:
        if remainder >= value:
            parts.append(f"{_words(remainder // value)} {label}")
            remainder %= value

    if remainder >= 100:
        parts.append(f"{ones[remainder // 100]} hundred")
        remainder %= 100

    if remainder:
        if remainder < 20:
            parts.append(ones[remainder])
        else:
            word = tens[remainder // 10]
            if remainder % 10:
                word += f"-{ones[remainder % 10]}"
            parts.append(word)

    return " ".join(parts)
