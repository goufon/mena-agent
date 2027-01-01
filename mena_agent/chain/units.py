"""Money and time in our own format: exact amounts in minimal units, UTC ISO time."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction

GRAM = "GRAM"  # the network currency, formerly Toncoin (renamed 15.06.2026)
GRAM_DECIMALS = 9
DEFAULT_JETTON_DECIMALS = 9  # TEP-64: decimals default to 9 when the jetton does not set them
MIN_UNIX_TIMESTAMP = 1_000_000_000  # 2001-09-09; smaller values in auction end_time are relative durations (e.g. 604800s)
INSTANT_SELL_AUCTION_BUFFER_S = 7200  # 2h post-auction window to claim NFT and accept Instant Sell


def valid_unix_ts(utime: int | None) -> int | None:
    """Return unix timestamp only when > MIN_UNIX_TIMESTAMP (filters 0 and relative durations like 604800s)."""
    if utime is None:
        return None
    val = int(utime)
    return val if val > MIN_UNIX_TIMESTAMP else None


def parse_iso_unix_ts(val: str | None) -> int | None:
    """Parse an ISO-8601 timestamp (naive assumed UTC) into a validated unix timestamp (> MIN_UNIX_TIMESTAMP)."""
    if not isinstance(val, str) or not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return valid_unix_ts(int(dt.timestamp()))
    except ValueError:
        return None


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
