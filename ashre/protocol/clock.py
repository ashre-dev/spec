"""Injectable clocks and ISO-8601 helpers.

Every service takes a ``Clock`` so TTLs (access tokens, quotes, reservations) are testable
without sleeping: tests pass a ``FrozenClock`` and call ``advance()``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """Anything with ``now() -> aware UTC datetime``."""

    def now(self) -> datetime: ...


class SystemClock:
    """Wall-clock time in UTC."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FrozenClock:
    """A clock that only moves when told to. Default start: 2027-01-15T10:00:00Z."""

    def __init__(self, start: datetime | str = "2027-01-15T10:00:00Z") -> None:
        self._now = parse_iso(start) if isinstance(start, str) else _aware(start)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float = 0, **kwargs: float) -> datetime:
        """Move forward by ``seconds`` plus any ``timedelta`` keyword (minutes=, hours=, days=)."""
        self._now = self._now + timedelta(seconds=seconds, **kwargs)
        return self._now

    def set(self, when: datetime | str) -> None:
        self._now = parse_iso(when) if isinstance(when, str) else _aware(when)


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("FrozenClock needs a timezone-aware datetime")
    return dt.astimezone(timezone.utc)


def utc_iso(dt: datetime) -> str:
    """Format an aware datetime as ISO-8601 UTC with millisecond precision and ``Z``."""
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    """Parse ISO-8601 (``Z`` or offset). Naive values are rejected."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"timestamp must include a timezone: {value!r}")
    return dt.astimezone(timezone.utc)


def now_iso(clock: Clock) -> str:
    """``utc_iso(clock.now())``."""
    return utc_iso(clock.now())


def plus_seconds_iso(clock: Clock, seconds: float) -> str:
    """ISO timestamp ``seconds`` after the clock's now."""
    return utc_iso(clock.now() + timedelta(seconds=seconds))


def is_past(value: str, clock: Clock) -> bool:
    """True when the ISO timestamp ``value`` is at or before the clock's now."""
    return parse_iso(value) <= clock.now()
