"""Money helpers.

Protocol amounts are decimal strings with exactly two places (``"18.00"``) plus an ISO 4217
currency. Payment processors use integer minor units (``1800``). Floats are refused everywhere
to avoid binary rounding errors.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

MINOR_UNITS: dict[str, int] = {"EUR": 2, "USD": 2, "GBP": 2, "INR": 2}
SUPPORTED_CURRENCIES = frozenset(MINOR_UNITS)
CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def parse_amount(value: str | int | Decimal) -> Decimal:
    """Parse a non-negative amount with at most two decimal places.

    Raises ``ValueError`` for floats, booleans, negatives, non-finite values, more than two
    decimal places, or unparsable strings.
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("amounts must be decimal strings, ints or Decimals, never floats")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid amount {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"invalid amount {value!r}")
    if d < 0:
        raise ValueError(f"amount must not be negative: {value!r}")
    if d != d.quantize(CENT):
        raise ValueError(f"amount has more than two decimal places: {value!r}")
    return d.quantize(CENT)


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
