"""Staff realm authentication: opaque server-side sessions, Argon2id + TOTP.
Shares no tables, secrets, cookies or code paths with the customer realm."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import StaffSession, StaffUser
from app.errors import ApiError
from app.security import totp
from app.security.tokens import new_token, token_hash
from app.services import audit
from app.services.audit import Actor, RequestMeta
from app.services.customer_auth import throttle_delay

STAFF_COOKIE = "__Host-cbg_staff"
STAFF_CSRF_COOKIE = "__Host-cbg_staff_csrf"
GENERIC = "Invalid email, password, or authentication code."


@dataclass(frozen=True, slots=True)
class StaffPrincipal:
    staff: StaffUser
    session: StaffSession

    @property
    def actor(self) -> Actor:
        return Actor(self.staff.id, self.staff.email, self.staff.role)


async def _fail(
    ctx: AppContext, session: AsyncSession, staff: StaffUser | None, email: str, why: str, meta: RequestMeta
) -> ApiError:
    now = ctx.clock.now()
    if staff is not None:
        staff.failed_login_count += 1
        delay = throttle_delay(staff.failed_login_count)
        if delay is not None:
            staff.login_throttle_until = now + delay
    await audit.append(
        session,
        now=now,
        actor=Actor(staff.id if staff else None, (staff.email if staff else email)[:254], staff.role if staff else None),
        category="auth",
        action="staff.login_failed",
        reason=why,
        meta=meta,
        target_type="staff",
        target_staff_id=staff.id if staff else None,
    )
    await session.commit()
    return ApiError(401, "invalid_credentials", GENERIC)


async def login(
    ctx: AppContext, session: AsyncSession, *, email: str, password: str, totp_code: str | None, meta: RequestMeta
) -> tuple[StaffUser, str, str]:
    now = ctx.clock.now()
    email = email.strip().lower()
    staff = await session.scalar(select(StaffUser).where(StaffUser.email == email).with_for_update())
    if staff is not None and staff.login_throttle_until is not None and now < staff.login_throttle_until:
        await _fail(ctx, session, staff, email, "throttled", meta)
        retry = int((staff.login_throttle_until - now).total_seconds()) + 1
        raise ApiError(429, "throttled", "Too many sign-in attempts. Try again later.", retry_after=retry)
    ok = await ctx.passwords.verify(staff.password_hash if staff else None, password)
    if staff is None or not ok:
        raise await _fail(ctx, session, staff, email, "bad_password" if staff else "unknown_email", meta)
    if staff.status != "active":
        raise await _fail(ctx, session, staff, email, "disabled", meta)
    if staff.totp_secret_enc is not None:
        secret = totp.decrypt_secret(ctx.settings.staff_totp_key_bytes, staff.id, staff.totp_secret_enc)
        step = totp.verify(secret, totp_code or "", now, staff.totp_last_step) if secret else None
        if step is None:
            raise await _fail(ctx, session, staff, email, "bad_totp", meta)
        staff.totp_last_step = step
    elif ctx.settings.mfa_required:
        raise await _fail(ctx, session, staff, email, "mfa_not_enrolled", meta)

    staff.failed_login_count = 0
    staff.login_throttle_until = None
    staff.last_login_at = now
    if ctx.passwords.needs_rehash(staff.password_hash):
        staff.password_hash = await ctx.passwords.hash(password)
    token = new_token()
    s = ctx.settings
    sess = StaffSession(
        id=uuid.uuid4(),
        staff_id=staff.id,
        token_hash=token_hash(token),
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(hours=s.cbg_staff_session_absolute_hours),
        ip=meta.ip,
        user_agent=(meta.user_agent or "")[:512] or None,
    )
    session.add(sess)
    await audit.append(
        session,
        now=now,
        actor=Actor(staff.id, staff.email, staff.role),
        category="auth",
        action="staff.login",
        reason=None,
        meta=meta,
        target_type="staff",
        target_staff_id=staff.id,
    )
    await session.commit()
    return staff, token, new_token(16)


async def authenticate(ctx: AppContext, session: AsyncSession, token: str | None) -> StaffPrincipal:
    unauth = ApiError(401, "unauthenticated", "Sign in to the staff dashboard.")
    if not token:
        raise unauth
    now = ctx.clock.now()
    row = await session.scalar(select(StaffSession).where(StaffSession.token_hash == token_hash(token)))
    if row is None or row.revoked_at is not None or now >= row.expires_at:
        raise unauth
    if now - row.last_seen_at > timedelta(minutes=ctx.settings.cbg_staff_session_idle_minutes):
        row.revoked_at = now
        await session.commit()
        raise unauth
    staff = await session.get(StaffUser, row.staff_id)
    if staff is None or staff.status != "active":
        raise unauth
    row.last_seen_at = now
    await session.commit()
    return StaffPrincipal(staff, row)


async def logout(ctx: AppContext, session: AsyncSession, principal: StaffPrincipal, meta: RequestMeta) -> None:
    now = ctx.clock.now()
    sess = await session.get(StaffSession, principal.session.id, with_for_update=True)
    if sess is not None and sess.revoked_at is None:
        sess.revoked_at = now
    await audit.append(
        session,
        now=now,
        actor=principal.actor,
        category="auth",
        action="staff.logout",
        reason=None,
        meta=meta,
        target_type="staff",
        target_staff_id=principal.staff.id,
    )
    await session.commit()
