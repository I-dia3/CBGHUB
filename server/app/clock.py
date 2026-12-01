"""Injected time source. Business logic never reads the wall clock directly."""

from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time as an aware UTC datetime."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FrozenClock:
    """Test clock: fixed until explicitly set or advanced."""

    def __init__(self, start: datetime) -> None:
        self._now = self._require_aware(start)

    @staticmethod
    def _require_aware(value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("FrozenClock requires an aware datetime")
        return value.astimezone(UTC)

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        self._now = self._require_aware(value)

    def advance(self, delta: timedelta) -> None:
        self._now += delta
