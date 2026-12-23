"""Money helpers.

Protocol amounts are decimal strings with exactly two places (``"18.00"``) plus an ISO 4217
currency. Payment processors use integer minor units (``1800``). Floats are refused everywhere
to avoid binary rounding errors.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

MINOR_UNITS: dict[str, int] = {"EUR": 2, "USD": 2, "GBP": 2, "INR": 2}
SUPPORTED_CURRENCIES = frozenset(MINOR_UNITS)
CENT = Decimal("0.01")
ZERO = Decimal("0.00")
_AMOUNT_RE = re.compile(r"^[0-9]{1,12}(\.[0-9]{1,2})?$")


def parse_amount(value: str | int | Decimal) -> Decimal:
    """Parse a non-negative amount with at most two decimal places.

    Strings must be plain ASCII decimals (``"18"``, ``"18.5"``, ``"18.50"``); exponents, signs,
    Unicode digits and more than 12 integer digits are refused. Floats and booleans are refused.
    Raises ``ValueError``.
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("amounts must be decimal strings, ints or Decimals, never floats")
    if isinstance(value, int):
        if value < 0 or value >= 10**12:
            raise ValueError(f"amount out of range: {value!r}")
        return Decimal(value).quantize(CENT)
    if isinstance(value, Decimal):
        if not value.is_finite() or value.is_signed() or value >= Decimal(10**12):
            raise ValueError(f"invalid amount {value!r}")
        if value != value.quantize(CENT):
            raise ValueError(f"amount has more than two decimal places: {value!r}")
        return value.quantize(CENT)
    text = str(value).strip()
    if not _AMOUNT_RE.fullmatch(text):
        raise ValueError(f"invalid amount {value!r}: expected a plain decimal with at most two places")
    try:
        return Decimal(text).quantize(CENT)
    except (InvalidOperation, ArithmeticError) as exc:  # pragma: no cover - regex already guards
        raise ValueError(f"invalid amount {value!r}") from exc


def parse_filter_amount(value: str | int | float | Decimal) -> Decimal:
    """Lenient parse for *search filters only*: also accepts floats, rounded half-up to cents."""
    if isinstance(value, bool):
        raise ValueError("invalid amount")
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")) or value < 0 or value >= 1e12:
            raise ValueError(f"invalid amount {value!r}")
        return Decimal(repr(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    if isinstance(value, str):
        try:
            d = Decimal(value.strip())
        except (InvalidOperation, ArithmeticError) as exc:
            raise ValueError(f"invalid amount {value!r}") from exc
        if not d.is_finite() or d < 0 or d >= Decimal(10**12):
            raise ValueError(f"invalid amount {value!r}")
        return d.quantize(CENT, rounding=ROUND_HALF_UP)
    return parse_amount(value)


def quantize(value: Decimal) -> Decimal:
    """Round half-up to cents (used for computed values such as discounts)."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def format_amount(value: Decimal | str | int) -> str:
    """Format as a two-decimal string. Computed Decimals are rounded half-up first."""
    d = value if isinstance(value, Decimal) else parse_amount(value)
    return f"{quantize(d):.2f}"


def normalize(value: str | int | Decimal) -> str:
    """Validate and normalize an amount to its canonical string (``"18" -> "18.00"``)."""
    return format_amount(parse_amount(value))


def check_currency(currency: str) -> str:
    """Return the upper-cased currency code or raise ``ValueError`` if unsupported."""
    code = str(currency).upper()
    if code not in SUPPORTED_CURRENCIES:
        raise ValueError(f"unsupported currency {currency!r}; supported: {sorted(SUPPORTED_CURRENCIES)}")
    return code


def to_minor(amount: str | int | Decimal, currency: str) -> int:
    """Convert an amount to integer minor units (``"18.00" EUR -> 1800``)."""
    exp = MINOR_UNITS[check_currency(currency)]
    return int((parse_amount(amount) * (10**exp)).to_integral_exact())


def from_minor(minor: int, currency: str) -> Decimal:
    """Convert integer minor units back to a Decimal amount."""
    if isinstance(minor, bool) or not isinstance(minor, int):
        raise ValueError("minor units must be an int")
    exp = MINOR_UNITS[check_currency(currency)]
    return (Decimal(minor) / (10**exp)).quantize(CENT)
