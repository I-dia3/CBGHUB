"""Creator Stamp signing keys: certificates, rotation, compromise (spec §3).

The stamp id is permanent (derived from key 1). Every key is bound to it by a
Stamp Authority certificate, issued once and stored (write-once in the DB).
Staff can rotate or flag keys but can never read, export or use them to sign.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from datetime import datetime

import branch_core
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import CreatorStamp, CreatorStampKey, User
from app.errors import ApiError
from app.security.keywrap import open_private_key, seal_private_key
from app.services import audit
from app.services.audit import Actor, RequestMeta


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def authority_keys(ctx: AppContext) -> list[tuple[str, bytes]]:
    """Trusted Stamp Authority keys: current + still-published retired ones."""
    s = ctx.settings
    keys = [(s.cbg_stamp_authority_key_id, bytes(branch_core.public_key_from_seed(s.stamp_authority_seed)))]
    for item in filter(None, (x.strip() for x in s.cbg_stamp_authority_retired_keys.split(","))):
        kid, _, pk = item.partition("=")
        keys.append((kid.strip(), base64.urlsafe_b64decode(pk.strip() + "=" * (-len(pk.strip()) % 4))))
    return keys


async def stamp_for_user(session: AsyncSession, user_id: uuid.UUID, *, lock: bool = False) -> CreatorStamp:
    stmt = select(CreatorStamp).where(CreatorStamp.user_id == user_id)
    stamp = await session.scalar(stmt.with_for_update() if lock else stmt)
    if stamp is None:
        raise ApiError(404, "no_stamp", "This account has no Creator Stamp.")
    return stamp


async def keys_for(session: AsyncSession, stamp: CreatorStamp) -> list[CreatorStampKey]:
    return list(
        (
            await session.scalars(
                select(CreatorStampKey).where(CreatorStampKey.stamp_id == stamp.id).order_by(CreatorStampKey.key_number)
            )
        ).all()
    )


async def active_key(session: AsyncSession, stamp: CreatorStamp, *, lock: bool = False) -> CreatorStampKey:
    stmt = select(CreatorStampKey).where(CreatorStampKey.stamp_id == stamp.id, CreatorStampKey.status == "active")
    key = await session.scalar(stmt.with_for_update() if lock else stmt)
    if key is None:
        raise ApiError(409, "no_active_key", "This Creator Stamp has no active signing key.")
    return key


def _issue_certificate(ctx: AppContext, stamp: CreatorStamp, key: CreatorStampKey, now: datetime) -> str:
    s = ctx.settings
    return branch_core.issue_stamp_key_certificate(
        kid=s.cbg_stamp_authority_key_id,
        creator_stamp_id=stamp.creator_stamp_id,
        key_number=key.key_number,
        public_key=bytes(key.public_key),
        not_before=int(key.valid_from.timestamp()),
        issued_at=int(now.timestamp()),
        authority_seed=s.stamp_authority_seed,
    )


async def ensure_certificate(ctx: AppContext, session: AsyncSession, stamp: CreatorStamp, key: CreatorStampKey) -> str:
    """Certificates are write-once; keys backfilled by migration 0002 get one on first use."""
    if key.certificate is None:
        key.certificate = _issue_certificate(ctx, stamp, key, ctx.clock.now())
        await session.flush()
    return key.certificate


def open_seed(ctx: AppContext, stamp: CreatorStamp, key: CreatorStampKey) -> bytes:
    return open_private_key(
        bytes(key.encrypted_private_key), key.key_envelope, stamp.creator_stamp_id, ctx.key_wrapper, key.key_number
    )


async def create_genesis_key(ctx: AppContext, session: AsyncSession, stamp: CreatorStamp, now: datetime) -> None:
    """Key 1 for a new stamp (same sealed material as the Phase 01 columns)."""
    key = CreatorStampKey(
        id=uuid.uuid4(),
        stamp_id=stamp.id,
        key_number=1,
        public_key=stamp.public_key,
        encrypted_private_key=stamp.encrypted_private_key,
        key_envelope=stamp.key_envelope,
        status="active",
        valid_from=now,
    )
    key.certificate = _issue_certificate(ctx, stamp, key, now)
    session.add(key)
    await session.flush()


async def _new_key(ctx: AppContext, session: AsyncSession, stamp: CreatorStamp, number: int, now: datetime) -> CreatorStampKey:
    kp = branch_core.generate_creator_keypair()
    ciphertext, envelope = seal_private_key(kp.private_key, stamp.creator_stamp_id, ctx.key_wrapper, number)
    key = CreatorStampKey(
        id=uuid.uuid4(),
        stamp_id=stamp.id,
        key_number=number,
        public_key=bytes(kp.public_key),
        encrypted_private_key=ciphertext,
        key_envelope=envelope,
        status="active",
        valid_from=now,
    )
    del kp
    key.certificate = _issue_certificate(ctx, stamp, key, now)
    session.add(key)
    return key


@dataclass(frozen=True, slots=True)
class Rotation:
    retired: int
    active: int


async def rotate(
    ctx: AppContext, session: AsyncSession, stamp: CreatorStamp, *, actor: Actor, reason: str, meta: RequestMeta,
    target_user: uuid.UUID,
) -> Rotation:
    """Retire the active key and activate a new one (caller holds the stamp lock and commits)."""
    now = ctx.clock.now()
    current = await active_key(session, stamp, lock=True)
    keys = await keys_for(session, stamp)
    current.status = "retired"
    current.retired_at = now
    await session.flush()  # the one-active index must see the retirement first
    new = await _new_key(ctx, session, stamp, max(k.key_number for k in keys) + 1, now)
    await session.flush()
    await audit.append(
        session,
        now=now,
        actor=actor,
        category="provenance",
        action="stamp.rotate",
        reason=reason,
        meta=meta,
        target_type="user",
        target_user_id=target_user,
        before={"active_key": current.key_number},
        after={"active_key": new.key_number, "retired_key": current.key_number},
    )
    return Rotation(current.key_number, new.key_number)


async def mark_compromised(
    ctx: AppContext,
    session: AsyncSession,
    stamp: CreatorStamp,
    *,
    key_number: int,
    compromised_at: datetime | None,
    actor: Actor,
    reason: str,
    meta: RequestMeta,
    target_user: uuid.UUID,
) -> int | None:
    """Flag a key compromised from `compromised_at` (≤ now). If it was the active
    key, a new key is activated in the same transaction. Returns the new key number."""
    now = ctx.clock.now()
    at = compromised_at or now
    if at > now:
        raise ApiError(400, "invalid_value", "A compromise can't be dated in the future.")
    key = await session.scalar(
        select(CreatorStampKey)
        .where(CreatorStampKey.stamp_id == stamp.id, CreatorStampKey.key_number == key_number)
        .with_for_update()
    )
    if key is None:
        raise ApiError(404, "not_found", "No such signing key.")
    if key.status == "compromised":
        raise ApiError(409, "invalid_transition", "This key is already marked compromised.")
    if at < key.valid_from:
        at = key.valid_from
    was_active = key.status == "active"
    before = {"key": key.key_number, "status": key.status}
    key.status = "compromised"
    key.compromised_at = at
    key.compromise_reason = reason
    if was_active:
        key.retired_at = now
    await session.flush()
    new_number = None
    if was_active:
        keys = await keys_for(session, stamp)
        new = await _new_key(ctx, session, stamp, max(k.key_number for k in keys) + 1, now)
        await session.flush()
        new_number = new.key_number
    await audit.append(
        session,
        now=now,
        actor=actor,
        category="provenance",
        action="stamp.key_compromise",
        reason=reason,
        meta=meta,
        target_type="user",
        target_user_id=target_user,
        before=before,
        after={"key": key.key_number, "status": "compromised", "compromised_at": at, "new_active_key": new_number},
    )
    return new_number


def key_view(key: CreatorStampKey) -> dict[str, object]:
    return {
        "key_number": key.key_number,
        "public_key": b64u(bytes(key.public_key)),
        "status": key.status,
        "valid_from": key.valid_from,
        "retired_at": key.retired_at,
        "compromised_at": key.compromised_at,
        "certificate": key.certificate,
    }


async def public_stamp(ctx: AppContext, session: AsyncSession, creator_stamp_id: str) -> dict[str, object]:
    stamp = await session.scalar(select(CreatorStamp).where(CreatorStamp.creator_stamp_id == creator_stamp_id))
    if stamp is None:
        raise ApiError(404, "not_found", "Unknown Creator Stamp.")
    keys = await keys_for(session, stamp)
    for k in keys:
        await ensure_certificate(ctx, session, stamp, k)
    await session.commit()
    return {"creator_stamp_id": stamp.creator_stamp_id, "pen_name": stamp.pen_name, "keys": [key_view(k) for k in keys]}


async def user_for_stamp(session: AsyncSession, stamp: CreatorStamp) -> User:
    user = await session.get(User, stamp.user_id)
    assert user is not None
    return user
