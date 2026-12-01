from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.clock import FrozenClock, SystemClock

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def test_frozen_clock_is_fixed_until_advanced():
    clock = FrozenClock(T0)
    assert clock.now() == T0
    assert clock.now() == T0
    clock.advance(timedelta(days=14))
    assert clock.now() == T0 + timedelta(days=14)


def test_frozen_clock_normalises_to_utc():
    clock = FrozenClock(datetime(2026, 12, 1, 14, 0, tzinfo=timezone(timedelta(hours=2))))
    assert clock.now() == T0
    assert clock.now().utcoffset() == timedelta(0)


def test_frozen_clock_rejects_naive_datetimes():
    with pytest.raises(ValueError):
        FrozenClock(datetime(2026, 12, 1))
    clock = FrozenClock(T0)
    with pytest.raises(ValueError):
        clock.set(datetime(2026, 12, 1))


def test_system_clock_is_aware_utc():
    assert SystemClock().now().utcoffset() == timedelta(0)
