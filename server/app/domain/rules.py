"""Pure staff rules: account-status state machine, RBAC, seats (spec §2.8, §5.2)."""

from __future__ import annotations

from dataclasses import dataclass

SUPER, SUPPORT, BILLING = "super_admin", "support", "billing"


@dataclass(frozen=True, slots=True)
class Transition:
    action: str  # audit action name
    sources: frozenset[str]
    target: str
    roles: frozenset[str]
    revokes_sessions: bool


TRANSITIONS: dict[str, Transition] = {
    "pause": Transition("user.pause", frozenset({"active"}), "paused", frozenset({SUPPORT, SUPER}), False),
    "freeze": Transition("user.freeze", frozenset({"active", "paused"}), "frozen", frozenset({SUPPORT, SUPER}), True),
    "lockout": Transition(
        "user.lockout", frozenset({"active", "paused", "frozen"}), "locked_out", frozenset({SUPER}), True
    ),
    "unlock": Transition("user.unlock", frozenset({"paused", "frozen"}), "active", frozenset({SUPPORT, SUPER}), False),
    "reactivate": Transition("user.reactivate", frozenset({"locked_out"}), "active", frozenset({SUPER}), False),
}

# Capability -> roles allowed (server-side source of truth; the UI mirrors it).
CAPABILITIES: dict[str, frozenset[str]] = {
    "users.read": frozenset({SUPER, SUPPORT, BILLING}),
    "devices.manage": frozenset({SUPER, SUPPORT}),
    "audit.read_all": frozenset({SUPER}),
    "audit.verify_chain": frozenset({SUPER}),
    "staff.manage": frozenset({SUPER}),
    # Phase 02 (D-P10): staff can rotate or flag keys; they can never sign or read them.
    "stamp.rotate": frozenset({SUPER, SUPPORT}),
    "stamp.compromise": frozenset({SUPER}),
    # Phase 05
    "billing.manage": frozenset({SUPER, BILLING}),
    "billing.unmatched": frozenset({SUPER}),
    "apps.manage": frozenset({SUPER}),
}

# Entitlement field -> (roles, audit action). One audit row per action.
ENTITLEMENT_FIELDS: dict[str, tuple[frozenset[str], str]] = {
    "subscription_status": (frozenset({SUPER, BILLING}), "subscription.update"),
    "trial_ends_at": (frozenset({SUPER, BILLING}), "subscription.update"),
    "past_due_since": (frozenset({SUPER, BILLING}), "subscription.update"),
    "story_cloud_quota": (frozenset({SUPER, BILLING}), "quota.update"),
    "device_seat_limit": (frozenset({SUPER, SUPPORT}), "seat_limit.update"),
}


def can(role: str, capability: str) -> bool:
    return role in CAPABILITIES[capability]


def allowed_status_actions(role: str, current_status: str) -> list[str]:
    return [name for name, t in TRANSITIONS.items() if role in t.roles and current_status in t.sources]


def seat_available(active_seats: int, limit: int) -> bool:
    return active_seats < limit
