"""Pure unit tests for domain.entitlement / domain.rules (no DB)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.entitlement import clamp_lease_expiry, evaluate
from app.domain.rules import TRANSITIONS, allowed_status_actions, seat_available

NOW = datetime(2027, 3, 1, tzinfo=UTC)
GRACE = timedelta(days=7)


@dataclass
class U:
    account_status: str = "active"
    subscription_status: str = "active"
    trial_ends_at: datetime | None = None
    past_due_since: datetime | None = None


@dataclass
class D:
    status: str = "active"


@dataclass
class A:
    status: str = "active"


def ev(user=None, device=None, app=None, now=NOW):  # noqa: ANN001, ANN202
    return evaluate(user or U(), device, app, now, past_due_grace=GRACE)


@pytest.mark.parametrize(
    ("user", "entitled", "code", "reason"),
    [
        (U(), True, None, None),
        (U(subscription_status="comped"), True, None, None),
        (U(subscription_status="trial", trial_ends_at=NOW + timedelta(seconds=1)), True, None, None),
        (U(subscription_status="trial", trial_ends_at=NOW), False, "paused", "subscription_ended"),
        (U(subscription_status="trial", trial_ends_at=None), False, "paused", "subscription_ended"),
        (U(subscription_status="past_due", past_due_since=NOW - GRACE + timedelta(seconds=1)), True, None, None),
        (U(subscription_status="past_due", past_due_since=NOW - GRACE), False, "paused", "subscription_ended"),
        (U(subscription_status="canceled"), False, "paused", "subscription_ended"),
        (U(account_status="paused"), False, "paused", "staff_pause"),
        (U(account_status="frozen"), False, "frozen", "staff_freeze"),
        (U(account_status="locked_out"), False, "locked_out", "staff_lockout"),
    ],
)
def test_matrix(user, entitled, code, reason):  # noqa: ANN001
    e = ev(user)
    assert (e.entitled, e.code, e.reason) == (entitled, code, reason)
    assert (e.message is None) == entitled


def test_entitlement_ends_at():
    assert ev(U(subscription_status="trial", trial_ends_at=NOW + timedelta(days=3))).entitlement_ends_at == NOW + timedelta(days=3)
    assert ev(U(subscription_status="past_due", past_due_since=NOW)).entitlement_ends_at == NOW + GRACE
    assert ev(U()).entitlement_ends_at is None


@pytest.mark.parametrize(
    ("user", "device", "code"),
    [
        # locked_out > frozen > device_revoked > paused
        (U(account_status="locked_out", subscription_status="canceled"), D("revoked"), "locked_out"),
        (U(account_status="frozen", subscription_status="canceled"), D("revoked"), "frozen"),
        (U(account_status="paused"), D("revoked"), "device_revoked"),
        (U(subscription_status="canceled"), D("revoked"), "device_revoked"),
        (U(account_status="paused", subscription_status="canceled"), D("active"), "paused"),
    ],
)
def test_precedence(user, device, code):  # noqa: ANN001
    assert ev(user, device).code == code


def test_app_disabled():
    assert ev(U(), D(), A("disabled")).code == "app_disabled"
    assert ev(U(account_status="frozen"), D(), A("disabled")).code == "frozen"


def test_naive_now_rejected():
    with pytest.raises(ValueError):
        ev(now=datetime(2027, 1, 1))


def test_lease_expiry_clamped_to_entitlement_end():
    e = ev(U(subscription_status="trial", trial_ends_at=NOW + timedelta(days=3)))
    assert clamp_lease_expiry(NOW, 14, e) == NOW + timedelta(days=3)
    assert clamp_lease_expiry(NOW, 14, ev(U())) == NOW + timedelta(days=14)


def test_state_machine_and_roles():
    assert allowed_status_actions("support", "active") == ["pause", "freeze"]
    assert allowed_status_actions("super_admin", "active") == ["pause", "freeze", "lockout"]
    assert allowed_status_actions("support", "locked_out") == []
    assert allowed_status_actions("super_admin", "locked_out") == ["reactivate"]
    assert allowed_status_actions("billing", "active") == []
    assert TRANSITIONS["freeze"].revokes_sessions and TRANSITIONS["lockout"].revokes_sessions
    assert not TRANSITIONS["pause"].revokes_sessions


def test_seats():
    assert seat_available(1, 2) and not seat_available(2, 2) and not seat_available(0, 0)
