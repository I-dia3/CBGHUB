"""Staff actions on customers, devices and staff (spec §5.3).

Every mutation is ONE transaction: authorise role -> lock the user row ->
check ``expected_version`` -> validate the transition -> apply -> bump
``version`` (and ``session_epoch`` for freeze/lock-out) -> write the audit
row(s). If the audit insert fails, the change rolls back with it.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import (
    SUBSCRIPTION_STATUSES,
    AdminAuditLog,
    CreatorStamp,
    LicensedDevice,
    StaffSession,
    StaffUser,
    User,
)
from app.domain.rules import ENTITLEMENT_FIELDS, SUPER, TRANSITIONS, can, seat_available
from app.errors import ApiError
from app.security import totp
from app.services import audit
from app.services.audit import Actor, RequestMeta
from app.services.customer_auth import revoke_all_sessions
from app.services.devices import active_seat_count

FORBIDDEN = "Your role does not allow this action."


def _forbid() -> ApiError:
    return ApiError(403, "forbidden", FORBIDDEN)


async def _lock_user(session: AsyncSession, user_id: uuid.UUID, expected_version: int) -> User:
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise ApiError(404, "not_found", "User not found.")
    if user.version != expected_version:
        raise ApiError(
            409,
            "version_conflict",
            "This account was changed by someone else. Reload and try again.",
            current_version=user.version,
        )
    return user


async def change_status(
    ctx: AppContext,
    session: AsyncSession,
    actor: Actor,
    *,
    user_id: uuid.UUID,
    action: str,
    reason: str,
    expected_version: int,
    meta: RequestMeta,
) -> tuple[User, AdminAuditLog]:
    t = TRANSITIONS.get(action)
    if t is None:
        raise ApiError(400, "invalid_action", "Unknown action.")
    if actor.role not in t.roles:
        raise _forbid()
    now = ctx.clock.now()
    user = await _lock_user(session, user_id, expected_version)
    if user.account_status not in t.sources:
        raise ApiError(409, "invalid_transition", f"Cannot {action} an account that is {user.account_status}.")
    before = {"account_status": user.account_status, "version": user.version}
    user.account_status = t.target
    user.version += 1
    user.updated_at = now
    after: dict[str, Any] = {"account_status": user.account_status, "version": user.version}
    if t.revokes_sessions:
        before["session_epoch"] = user.session_epoch
        user.session_epoch += 1
        after["session_epoch"] = user.session_epoch
        after["sessions_revoked"] = await revoke_all_sessions(session, user.id, now)
    row = await audit.append(
        session,
        now=now,
        actor=actor,
        category="account",
        action=t.action,
        reason=reason,
        meta=meta,
        target_type="user",
        target_user_id=user.id,
        before=before,
        after=after,
    )
    await session.commit()
    return user, row


async def _lock_device(session: AsyncSession, user: User, device_id: uuid.UUID) -> LicensedDevice:
    device = await session.scalar(
        select(LicensedDevice)
        .where(LicensedDevice.id == device_id, LicensedDevice.user_id == user.id)
        .with_for_update()
    )
    if device is None:
        raise ApiError(404, "not_found", "Device not found.")
    return device


async def revoke_device(
    ctx: AppContext,
    session: AsyncSession,
    actor: Actor,
    *,
    user_id: uuid.UUID,
    device_id: uuid.UUID,
    reason: str,
    expected_version: int,
    meta: RequestMeta,
) -> tuple[LicensedDevice, AdminAuditLog]:
    if not can(actor.role or "", "devices.manage"):
        raise _forbid()
    now = ctx.clock.now()
    user = await _lock_user(session, user_id, expected_version)
    device = await _lock_device(session, user, device_id)
    if device.status == "revoked":
        raise ApiError(409, "invalid_transition", "This device is already revoked.")
    device.status = "revoked"
    device.revoked_at = now
    # The current token hash is kept only so the next refresh can be answered
    # with an authoritative, signed `device_revoked` (it can never mint a
    # lease again); the retry-grace token is cleared outright.
    device.prev_device_token_hash = None
    user.version += 1
    user.updated_at = now
    row = await audit.append(
        session,
        now=now,
        actor=actor,
        category="device",
        action="device.revoke",
        reason=reason,
        meta=meta,
        target_type="device",
        target_user_id=user.id,
        target_device_id=device.id,
        before={"status": "active"},
        after={"status": "revoked", "version": user.version},
    )
    await session.commit()
    return device, row


async def reinstate_device(
    ctx: AppContext,
    session: AsyncSession,
    actor: Actor,
    *,
    user_id: uuid.UUID,
    device_id: uuid.UUID,
    reason: str,
    expected_version: int,
    meta: RequestMeta,
) -> tuple[LicensedDevice, AdminAuditLog]:
    if not can(actor.role or "", "devices.manage"):
        raise _forbid()
    now = ctx.clock.now()
    user = await _lock_user(session, user_id, expected_version)
    device = await _lock_device(session, user, device_id)
    if device.status != "revoked":
        raise ApiError(409, "invalid_transition", "Only revoked devices can be reinstated.")
    if not seat_available(await active_seat_count(session, user.id, device.app_id), user.device_seat_limit):
        raise ApiError(409, "seat_limit_reached", "No free seat. Revoke another device or raise the seat limit first.")
    device.status = "active"
    device.revoked_at = None
    user.version += 1
    user.updated_at = now
    row = await audit.append(
        session,
        now=now,
        actor=actor,
        category="device",
        action="device.reinstate",
        reason=reason,
        meta=meta,
        target_type="device",
        target_user_id=user.id,
        target_device_id=device.id,
        before={"status": "revoked"},
        after={"status": "active", "version": user.version},
    )
    await session.commit()
    return device, row


async def update_entitlements(
    ctx: AppContext,
    session: AsyncSession,
    actor: Actor,
    *,
    user_id: uuid.UUID,
    changes: dict[str, Any],
    reason: str,
    expected_version: int,
    meta: RequestMeta,
) -> tuple[User, list[AdminAuditLog]]:
    if not changes:
        raise ApiError(400, "no_changes", "Nothing to change.")
    denied = [f for f in changes if actor.role not in ENTITLEMENT_FIELDS[f][0]]
    if denied:
        raise ApiError(403, "forbidden", FORBIDDEN, fields=sorted(denied))
    if "subscription_status" in changes and changes["subscription_status"] not in SUBSCRIPTION_STATUSES:
        raise ApiError(400, "invalid_value", "Unknown subscription status.")
    now = ctx.clock.now()
    user = await _lock_user(session, user_id, expected_version)

    changes = dict(changes)
    new_sub = changes.get("subscription_status", user.subscription_status)
    if "subscription_status" in changes and "past_due_since" not in changes:
        if new_sub == "past_due" and user.past_due_since is None:
            changes["past_due_since"] = now  # starts the grace clock
        elif new_sub != "past_due" and user.past_due_since is not None:
            changes["past_due_since"] = None

    groups: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for field, value in changes.items():
        old = getattr(user, field)
        if old == value:
            continue
        action = ENTITLEMENT_FIELDS[field][1]
        before, after = groups.setdefault(action, ({}, {}))
        before[field] = old
        after[field] = value
        setattr(user, field, value)
        if field in ("story_cloud_quota", "device_seat_limit"):
            setattr(user, f"{field}_override", value)  # Phase 05: staff intent survives plan changes
    if not groups:
        raise ApiError(400, "no_changes", "Those values are already set.")
    user.version += 1
    user.updated_at = now
    rows = []
    for action, (before, after) in groups.items():
        rows.append(
            await audit.append(
                session,
                now=now,
                actor=actor,
                category="entitlement",
                action=action,
                reason=reason,
                meta=meta,
                target_type="user",
                target_user_id=user.id,
                before=before,
                after={**after, "version": user.version},
            )
        )
    await session.commit()
    return user, rows


# --------------------------------------------------------------- queries ---


def _encode_cursor(*parts: str) -> str:
    return base64.urlsafe_b64encode("|".join(parts).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> list[str]:
    try:
        return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode().split("|")
    except Exception as exc:  # noqa: BLE001
        raise ApiError(400, "invalid_cursor", "Invalid cursor.") from exc


async def search_users(
    session: AsyncSession, *, q: str | None, status: str | None, subscription: str | None, cursor: str | None, limit: int
) -> tuple[list[tuple[User, str | None]], str | None]:
    stmt = select(User, CreatorStamp.creator_stamp_id).outerjoin(CreatorStamp, CreatorStamp.user_id == User.id)
    if q:
        q = q.strip()
        conds = [
            User.email.ilike(f"%{_escape_like(q)}%"),
            CreatorStamp.creator_stamp_id.ilike(f"{_escape_like(q)}%"),
            exists().where(
                and_(
                    LicensedDevice.user_id == User.id,
                    or_(
                        LicensedDevice.device_name.ilike(f"%{_escape_like(q)}%"),
                        LicensedDevice.device_id_hash.like(f"{_escape_like(q.lower())}%"),
                    ),
                )
            ),
        ]
        try:
            conds.append(User.id == uuid.UUID(q))
        except ValueError:
            pass
        stmt = stmt.where(or_(*conds))
    if status:
        stmt = stmt.where(User.account_status == status)
    if subscription:
        stmt = stmt.where(User.subscription_status == subscription)
    if cursor:
        ts, uid = _decode_cursor(cursor)
        try:
            cts, cid = datetime.fromisoformat(ts), uuid.UUID(uid)
        except ValueError as exc:
            raise ApiError(400, "invalid_cursor", "Invalid cursor.") from exc
        stmt = stmt.where(or_(User.created_at < cts, and_(User.created_at == cts, User.id < cid)))
    rows = (await session.execute(stmt.order_by(User.created_at.desc(), User.id.desc()).limit(limit + 1))).all()
    items = [(r[0], r[1]) for r in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        last = items[-1][0]
        next_cursor = _encode_cursor(last.created_at.isoformat(), str(last.id))
    return items, next_cursor


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True, slots=True)
class AuditFilter:
    actor: str | None = None
    action: str | None = None
    category: str | None = None
    target_user: uuid.UUID | None = None
    target_device: uuid.UUID | None = None
    from_: datetime | None = None
    to: datetime | None = None


async def list_audit(
    session: AsyncSession, viewer: Actor, f: AuditFilter, *, cursor: str | None, limit: int
) -> tuple[list[AdminAuditLog], str | None]:
    stmt = select(AdminAuditLog)
    if not can(viewer.role or "", "audit.read_all"):
        stmt = stmt.where(AdminAuditLog.staff_id == viewer.staff_id)  # own entries only
    if f.actor:
        try:
            stmt = stmt.where(AdminAuditLog.staff_id == uuid.UUID(f.actor))
        except ValueError:
            stmt = stmt.where(AdminAuditLog.actor_email == f.actor.strip().lower())
    if f.action:
        stmt = stmt.where(AdminAuditLog.action == f.action)
    if f.category:
        stmt = stmt.where(AdminAuditLog.category == f.category)
    if f.target_user:
        stmt = stmt.where(AdminAuditLog.target_user_id == f.target_user)
    if f.target_device:
        stmt = stmt.where(AdminAuditLog.target_device_id == f.target_device)
    if f.from_:
        stmt = stmt.where(AdminAuditLog.occurred_at >= f.from_)
    if f.to:
        stmt = stmt.where(AdminAuditLog.occurred_at < f.to)
    if cursor:
        (raw,) = _decode_cursor(cursor)
        if not raw.isdigit():
            raise ApiError(400, "invalid_cursor", "Invalid cursor.")
        stmt = stmt.where(AdminAuditLog.id < int(raw))
    rows = list((await session.scalars(stmt.order_by(AdminAuditLog.id.desc()).limit(limit + 1))).all())
    next_cursor = _encode_cursor(str(rows[limit - 1].id)) if len(rows) > limit else None
    return rows[:limit], next_cursor


# ------------------------------------------------- staff management (CLI) ---


@dataclass(frozen=True, slots=True)
class NewStaff:
    staff: StaffUser
    totp_secret: str | None
    provisioning_uri: str | None


async def create_staff(
    ctx: AppContext,
    session: AsyncSession,
    actor: Actor,
    *,
    email: str,
    display_name: str,
    password: str,
    role: str,
    with_totp: bool,
    reason: str,
    meta: RequestMeta | None = None,
) -> NewStaff:
    if actor.staff_id is not None and actor.role != SUPER:
        raise _forbid()
    if not with_totp and ctx.settings.mfa_required:
        raise ApiError(400, "mfa_required", "TOTP is mandatory for staff in this environment.")
    now = ctx.clock.now()
    email = email.strip().lower()
    if await session.scalar(select(StaffUser.id).where(StaffUser.email == email)):
        raise ApiError(409, "email_taken", "A staff account with this email already exists.")
    staff = StaffUser(
        id=uuid.uuid4(),
        email=email,
        display_name=display_name,
        password_hash=await ctx.passwords.hash(password),
        role=role,
        status="active",
        failed_login_count=0,
        created_at=now,
    )
    secret = uri = None
    if with_totp:
        secret = totp.new_secret()
        staff.totp_secret_enc = totp.encrypt_secret(ctx.settings.staff_totp_key_bytes, staff.id, secret)
        staff.mfa_enrolled_at = now
        uri = totp.provisioning_uri(secret, email)
    session.add(staff)
    await session.flush()
    await audit.append(
        session,
        now=now,
        actor=actor,
        category="staff",
        action="staff.create",
        reason=reason,
        meta=meta or RequestMeta(),
        target_type="staff",
        target_staff_id=staff.id,
        after={"role": role, "status": "active", "mfa": with_totp},
    )
    await session.commit()
    return NewStaff(staff, secret, uri)


async def _active_super_admins(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(StaffUser).where(StaffUser.role == SUPER, StaffUser.status == "active")
        )
        or 0
    )


async def _lock_staff(session: AsyncSession, email: str) -> StaffUser:
    # Serialise staff changes so the "last super_admin" check can't race.
    await session.execute(select(func.pg_advisory_xact_lock(0x43424753)))  # "CBGS"
    staff = await session.scalar(select(StaffUser).where(StaffUser.email == email.strip().lower()).with_for_update())
    if staff is None:
        raise ApiError(404, "not_found", "Staff account not found.")
    return staff


async def disable_staff(
    ctx: AppContext, session: AsyncSession, actor: Actor, *, email: str, reason: str, meta: RequestMeta | None = None
) -> StaffUser:
    if actor.staff_id is not None and actor.role != SUPER:
        raise _forbid()
    now = ctx.clock.now()
    staff = await _lock_staff(session, email)
    if actor.staff_id == staff.id:
        raise ApiError(409, "self_action", "Staff cannot disable themselves.")
    if staff.status == "disabled":
        raise ApiError(409, "invalid_transition", "Already disabled.")
    if staff.role == SUPER and await _active_super_admins(session) <= 1:
        raise ApiError(409, "last_super_admin", "The last active super_admin cannot be disabled.")
    staff.status = "disabled"
    await session.execute(
        update(StaffSession)
        .where(StaffSession.staff_id == staff.id, StaffSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await audit.append(
        session,
        now=now,
        actor=actor,
        category="staff",
        action="staff.disable",
        reason=reason,
        meta=meta or RequestMeta(),
        target_type="staff",
        target_staff_id=staff.id,
        before={"status": "active"},
        after={"status": "disabled"},
    )
    await session.commit()
    return staff


async def change_staff_role(
    ctx: AppContext,
    session: AsyncSession,
    actor: Actor,
    *,
    email: str,
    role: str,
    reason: str,
    meta: RequestMeta | None = None,
) -> StaffUser:
    if actor.staff_id is not None and actor.role != SUPER:
        raise _forbid()
    now = ctx.clock.now()
    staff = await _lock_staff(session, email)
    if actor.staff_id == staff.id:
        raise ApiError(409, "self_action", "Staff cannot change their own role.")
    if staff.role == role:
        raise ApiError(400, "no_changes", "Role unchanged.")
    if staff.role == SUPER and staff.status == "active" and await _active_super_admins(session) <= 1:
        raise ApiError(409, "last_super_admin", "The last active super_admin cannot be demoted.")
    before = {"role": staff.role}
    staff.role = role
    # Role changes take effect on next sign-in.
    await session.execute(
        update(StaffSession)
        .where(StaffSession.staff_id == staff.id, StaffSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await audit.append(
        session,
        now=now,
        actor=actor,
        category="staff",
        action="staff.role_change",
        reason=reason,
        meta=meta or RequestMeta(),
        target_type="staff",
        target_staff_id=staff.id,
        before=before,
        after={"role": role},
    )
    await session.commit()
    return staff
