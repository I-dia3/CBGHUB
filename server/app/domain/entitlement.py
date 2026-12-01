"""Effective entitlement — ONE pure function shared by login, device
activation, lease refresh, ``GET /me`` and the admin user view (spec §2.8).

No I/O, no clock reads: ``now`` and the policy are arguments.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol


class UserLike(Protocol):
    account_status: str
    subscription_status: str
    trial_ends_at: datetime | None
    past_due_since: datetime | None


class DeviceLike(Protocol):
    status: str


class AppLike(Protocol):
    status: str


@dataclass(frozen=True, slots=True)
class Entitlement:
    entitled: bool
    code: str | None = None  # paused | frozen | locked_out | device_revoked | app_disabled
    reason: str | None = None  # staff_pause | subscription_ended | staff_freeze | ...
    message: str | None = None
    entitlement_ends_at: datetime | None = None

    @property
    def http_status(self) -> int:
        return 200 if self.entitled else 403

    def as_dict(self) -> dict[str, object]:
        return {
            "entitled": self.entitled,
            "code": self.code,
            "reason": self.reason,
            "message": self.message,
            "entitlement_ends_at": self.entitlement_ends_at,
        }


MESSAGES = {
    "staff_lockout": "This account has been locked. Contact support.",
    "staff_freeze": "This account is temporarily frozen while we review it. Contact support.",
    "staff_pause": "This account is paused. Contact support for details.",
    "staff_revoked": "This device has been removed from your account.",
    "subscription_ended": "Your subscription or trial has ended.",
    "app_disabled": "This app is currently unavailable.",
}


def _deny(code: str, reason: str) -> Entitlement:
    return Entitlement(False, code, reason, MESSAGES[reason])


def evaluate(
    user: UserLike,
    device: DeviceLike | None,
    app: AppLike | None,
    now: datetime,
    *,
    past_due_grace: timedelta,
) -> Entitlement:
    """Precedence (spec §2.8): locked_out > frozen > device_revoked > paused
    (staff pause, then subscription lapse). ``app_disabled`` sits between
    device and pause checks.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if user.account_status not in ("active", "paused", "frozen", "locked_out"):
        raise ValueError(f"unknown account_status {user.account_status!r}")

    if user.account_status == "locked_out":
        return _deny("locked_out", "staff_lockout")
    if user.account_status == "frozen":
        return _deny("frozen", "staff_freeze")
    if device is not None and device.status == "revoked":
        return _deny("device_revoked", "staff_revoked")
    if user.account_status == "paused":
        return _deny("paused", "staff_pause")

    # app availability
    if app is not None and app.status != "active":
        return _deny("app_disabled", "app_disabled")

    # 3. subscription
    sub = user.subscription_status
    if sub in ("active", "comped"):
        return Entitlement(True)
    if sub == "trial":
        ends = user.trial_ends_at
        if ends is not None and now < ends:
            return Entitlement(True, entitlement_ends_at=ends)
        return _deny("paused", "subscription_ended")
    if sub == "past_due":
        since = user.past_due_since or now
        ends = since + past_due_grace
        if now < ends:
            return Entitlement(True, entitlement_ends_at=ends)
        return _deny("paused", "subscription_ended")
    if sub == "canceled":
        return _deny("paused", "subscription_ended")
    raise ValueError(f"unknown subscription_status {sub!r}")


def clamp_lease_expiry(now: datetime, ttl_days: int, ent: Entitlement) -> datetime:
    """Rolling ``now + TTL``, clamped to the end of the entitlement window."""
    expiry = now + timedelta(days=ttl_days)
    if ent.entitlement_ends_at is not None and ent.entitlement_ends_at < expiry:
        expiry = ent.entitlement_ends_at
    return expiry
