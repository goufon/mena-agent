"""Money and time in our own format: exact amounts in minimal units, UTC ISO time."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction

GRAM = "GRAM"  # the network currency, formerly Toncoin (renamed 15.06.2026)
GRAM_DECIMALS = 9
DEFAULT_JETTON_DECIMALS = 9  # TEP-64: decimals default to 9 when the jetton does not set them


def iso_time(utime: int | None) -> str | None:
    if utime is None:
        return None
    return datetime.fromtimestamp(int(utime), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def amount(currency: str, minimal_units: int, decimals: int, *, exact: bool) -> dict:
    return {
        "currency": currency,
        "minimal_units": str(minimal_units),
        "decimals": decimals,
        "value": fmt(Fraction(minimal_units, 10**decimals)),
        "exact": exact,
    }


def fmt(x: Fraction) -> str:
    text = format(Decimal(x.numerator) / Decimal(x.denominator), "f")
    if "." in text:  # strip zeros only after the decimal point: 10 stays 10
        text = text.rstrip("0").rstrip(".")
    return text
