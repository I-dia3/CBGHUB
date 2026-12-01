"""Append-only, hash-chained admin audit log (spec §2.6–2.7).

``entry_hash = SHA-256(prev_hash ‖ canonical_json(fields))`` where ``fields``
is every column except ``id``/``prev_hash``/``entry_hash``. Inserts hold a
transaction-scoped advisory lock so the chain stays linear, and the row is
written in the SAME transaction as the change it records.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AdminAuditLog

GENESIS = b"\x00" * 32
CHAIN_LOCK_KEY = 0x43424741  # "CBGA"


@dataclass(frozen=True, slots=True)
class Actor:
    staff_id: uuid.UUID | None
    email: str
    role: str | None

    @classmethod
    def cli(cls, name: str) -> Actor:
        return cls(None, f"cli:{name}", None)


@dataclass(frozen=True, slots=True)
class RequestMeta:
    ip: str | None = None
    user_agent: str | None = None
    request_id: str | None = None


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _id(v: uuid.UUID | None) -> str | None:
    return str(v) if v is not None else None


def entry_fields(row: AdminAuditLog) -> dict[str, Any]:
    return {
        "occurred_at": _iso(row.occurred_at),
        "staff_id": _id(row.staff_id),
        "actor_email": row.actor_email,
        "actor_role": row.actor_role,
        "category": row.category,
        "action": row.action,
        "target_type": row.target_type,
        "target_user_id": _id(row.target_user_id),
        "target_device_id": _id(row.target_device_id),
        "target_staff_id": _id(row.target_staff_id),
        "reason": row.reason,
        "before_state": row.before_state,
        "after_state": row.after_state,
        "ip": row.ip,
        "user_agent": row.user_agent,
        "request_id": row.request_id,
    }


def canonical(fields: dict[str, Any]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def compute_entry_hash(prev_hash: bytes, fields: dict[str, Any]) -> bytes:
    return hashlib.sha256(prev_hash + canonical(fields)).digest()


def jsonable_state(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Only JSON-native values go into before/after so jsonb round-trips exactly."""
    if state is None:
        return None
    out: dict[str, Any] = {}
    for k, v in state.items():
        if isinstance(v, datetime):
            v = _iso(v)
        elif isinstance(v, uuid.UUID):
            v = str(v)
        elif not (v is None or isinstance(v, (str, int, bool))):
            raise TypeError(f"audit state value for {k!r} must be JSON-native")
        out[k] = v
    return out


async def append(
    session: AsyncSession,
    *,
    now: datetime,
    actor: Actor,
    category: str,
    action: str,
    reason: str | None,
    meta: RequestMeta,
    target_type: str | None = None,
    target_user_id: uuid.UUID | None = None,
    target_device_id: uuid.UUID | None = None,
    target_staff_id: uuid.UUID | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> AdminAuditLog:
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": CHAIN_LOCK_KEY})
    prev = await session.scalar(select(AdminAuditLog.entry_hash).order_by(AdminAuditLog.id.desc()).limit(1))
    row = AdminAuditLog(
        occurred_at=now,
        staff_id=actor.staff_id,
        actor_email=actor.email,
        actor_role=actor.role,
        category=category,
        action=action,
        target_type=target_type,
        target_user_id=target_user_id,
        target_device_id=target_device_id,
        target_staff_id=target_staff_id,
        reason=reason,
        before_state=jsonable_state(before),
        after_state=jsonable_state(after),
        ip=meta.ip,
        user_agent=meta.user_agent,
        request_id=meta.request_id,
        prev_hash=prev or GENESIS,
    )
    row.entry_hash = compute_entry_hash(row.prev_hash, entry_fields(row))
    session.add(row)
    await session.flush()
    return row


@dataclass(frozen=True, slots=True)
class ChainReport:
    ok: bool
    checked: int
    first_broken_id: int | None = None
    problem: str | None = None
    # Hex of the newest entry_hash. Record it externally (e.g. in the ops log)
    # to also detect truncation of the newest rows, which a chain alone can't.
    head_hash: str | None = None


async def _rows(session: AsyncSession, batch: int = 1000) -> AsyncIterator[AdminAuditLog]:
    last = 0
    while True:
        rows = (
            await session.scalars(
                select(AdminAuditLog).where(AdminAuditLog.id > last).order_by(AdminAuditLog.id).limit(batch)
            )
        ).all()
        if not rows:
            return
        for r in rows:
            yield r
        last = rows[-1].id
        session.expunge_all()


async def verify_chain(session: AsyncSession) -> ChainReport:
    """Recompute every link; report the first broken one."""
    prev = GENESIS
    checked = 0
    async for row in _rows(session):
        if row.prev_hash != prev:
            return ChainReport(False, checked, row.id, "prev_hash does not match the previous entry (row removed?)")
        if compute_entry_hash(row.prev_hash, entry_fields(row)) != row.entry_hash:
            return ChainReport(False, checked, row.id, "entry_hash mismatch (row modified)")
        prev = row.entry_hash
        checked += 1
    return ChainReport(True, checked, head_hash=prev.hex() if checked else None)
