"""Customer realm: registration, sessions, refresh rotation, email flows."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import AuthSession, CreatorStamp, EmailToken, User
from app.errors import ApiError
from app.security.customer_jwt import issue_access_token
from app.security.tokens import new_token, token_hash
from app.services import stamps
from app.services.audit import RequestMeta
from app.services.mailer import Mail, send_safely

log = logging.getLogger("cbg.auth")

THROTTLE_AFTER = 5
THROTTLE_BASE = timedelta(seconds=30)
THROTTLE_MAX = timedelta(minutes=15)
VERIFY_TTL = timedelta(hours=48)
RESET_TTL = timedelta(hours=1)
GENERIC_LOGIN_ERROR = "Email or password is incorrect."


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    access: str
    refresh: str
    csrf: str


def normalise_email(email: str) -> str:
    return email.strip().lower()


def throttle_delay(failures: int) -> timedelta | None:
    if failures < THROTTLE_AFTER:
        return None
    return min(THROTTLE_BASE * (2 ** (failures - THROTTLE_AFTER)), THROTTLE_MAX)


async def _new_session(
    ctx: AppContext, session: AsyncSession, user: User, meta: RequestMeta, now: datetime
) -> IssuedTokens:
    refresh = new_token()
    row = AuthSession(
        id=uuid.uuid4(),
        user_id=user.id,
        refresh_token_hash=token_hash(refresh),
        created_at=now,
        last_used_at=now,
        expires_at=now + timedelta(days=ctx.settings.cbg_refresh_token_ttl_days),
        ip=meta.ip,
        user_agent=(meta.user_agent or "")[:512] or None,
    )
    session.add(row)
    await session.flush()
    return IssuedTokens(_access(ctx, user, row.id, now), refresh, new_token(16))


def _access(ctx: AppContext, user: User, session_id: uuid.UUID, now: datetime) -> str:
    return issue_access_token(
        ctx.settings.cbg_jwt_secret_customer,
        user_id=user.id,
        session_id=session_id,
        session_epoch=user.session_epoch,
        now=now,
        ttl_seconds=ctx.settings.cbg_access_token_ttl_seconds,
    )


async def _email_token(session: AsyncSession, user: User, purpose: str, now: datetime, ttl: timedelta) -> str:
    raw = new_token()
    session.add(
        EmailToken(token_hash=token_hash(raw), user_id=user.id, purpose=purpose, created_at=now, expires_at=now + ttl)
    )
    await session.flush()
    return raw


def _verify_mail(ctx: AppContext, user: User, token: str) -> Mail:
    link = f"{ctx.settings.cbg_auth_public_url}/verify-email#token={token}"
    body = f"Hi {user.display_name},\n\nConfirm your CreateBeGreat email address:\n{link}\n\nThis link expires in 48 hours."
    return Mail(user.email, "Confirm your CreateBeGreat email", body, "verify_email", token)


async def register(
    ctx: AppContext, session: AsyncSession, *, email: str, password: str, display_name: str, meta: RequestMeta
) -> tuple[User, CreatorStamp, IssuedTokens]:
    """users row + Creator Stamp (+ session) in ONE transaction."""
    now = ctx.clock.now()
    email = normalise_email(email)
    if await session.scalar(select(User.id).where(User.email == email)):
        raise ApiError(409, "email_taken", "An account with this email already exists.")
    password_hash = await ctx.passwords.hash(password)
    s = ctx.settings
    user = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=password_hash,
        display_name=display_name.strip(),
        account_status="active",
        subscription_status="trial",
        trial_ends_at=now + timedelta(days=s.cbg_trial_days),
        story_cloud_quota=s.cbg_default_story_cloud_quota,
        device_seat_limit=s.cbg_default_device_seat_limit,
        session_epoch=0,
        version=1,
        failed_login_count=0,
        created_at=now,
        updated_at=now,
        last_login_at=now,
    )
    session.add(user)
    try:
        await session.flush()
        stamp = await stamps.issue_stamp(ctx, session, user, now)
        tokens = await _new_session(ctx, session, user, meta, now)
        verify_token = await _email_token(session, user, "verify_email", now, VERIFY_TTL)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ApiError(409, "email_taken", "An account with this email already exists.") from exc
    await send_safely(ctx.mailer, _verify_mail(ctx, user, verify_token))
    return user, stamp, tokens


async def login(
    ctx: AppContext, session: AsyncSession, *, email: str, password: str, meta: RequestMeta
) -> tuple[User, IssuedTokens]:
    now = ctx.clock.now()
    user = await session.scalar(select(User).where(User.email == normalise_email(email)).with_for_update())
    if user is not None and user.login_throttle_until is not None and now < user.login_throttle_until:
        retry = int((user.login_throttle_until - now).total_seconds()) + 1
        raise ApiError(429, "throttled", "Too many sign-in attempts. Try again later.", retry_after=retry)
    ok = await ctx.passwords.verify(user.password_hash if user else None, password)
    if user is None or not ok:
        if user is not None:
            user.failed_login_count += 1
            delay = throttle_delay(user.failed_login_count)
            if delay is not None:
                user.login_throttle_until = now + delay
            await session.commit()
        raise ApiError(401, "invalid_credentials", GENERIC_LOGIN_ERROR)
    if user.account_status == "locked_out":
        # Only revealed after a correct password.
        await session.commit()
        raise ApiError(403, "locked_out", "This account has been locked. Contact support.", reason="staff_lockout")
    user.failed_login_count = 0
    user.login_throttle_until = None
    user.last_login_at = now
    if ctx.passwords.needs_rehash(user.password_hash or ""):
        user.password_hash = await ctx.passwords.hash(password)
    tokens = await _new_session(ctx, session, user, meta, now)
    await session.commit()
    return user, tokens


async def refresh(ctx: AppContext, session: AsyncSession, *, refresh_token: str | None) -> tuple[User, IssuedTokens]:
    now = ctx.clock.now()
    if not refresh_token:
        raise ApiError(401, "invalid_refresh", "Please sign in again.")
    h = token_hash(refresh_token)
    row = await session.scalar(select(AuthSession).where(AuthSession.refresh_token_hash == h).with_for_update())
    if row is None:
        reused = await session.scalar(
            select(AuthSession).where(AuthSession.prev_refresh_token_hash == h).with_for_update()
        )
        if reused is not None and reused.revoked_at is None:
            reused.revoked_at = now
            await session.commit()
            log.warning("security.refresh_token_reuse session=%s user=%s", reused.id, reused.user_id)
        raise ApiError(401, "invalid_refresh", "Please sign in again.")
    if row.revoked_at is not None or now >= row.expires_at:
        raise ApiError(401, "invalid_refresh", "Please sign in again.")
    user = await session.get(User, row.user_id)
    if user is None or user.account_status == "locked_out":
        row.revoked_at = now
        await session.commit()
        raise ApiError(401, "invalid_refresh", "Please sign in again.")
    new_refresh = new_token()
    row.prev_refresh_token_hash = row.refresh_token_hash
    row.refresh_token_hash = token_hash(new_refresh)
    row.last_used_at = now
    tokens = IssuedTokens(_access(ctx, user, row.id, now), new_refresh, new_token(16))
    await session.commit()
    return user, tokens


async def logout(ctx: AppContext, session: AsyncSession, *, session_id: uuid.UUID) -> None:
    await session.execute(
        update(AuthSession)
        .where(AuthSession.id == session_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=ctx.clock.now())
    )
    await session.commit()


async def revoke_all_sessions(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> int:
    result = await session.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    return result.rowcount or 0


async def _consume(session: AsyncSession, raw: str, purpose: str, now: datetime) -> EmailToken:
    row = await session.scalar(
        select(EmailToken).where(EmailToken.token_hash == token_hash(raw), EmailToken.purpose == purpose).with_for_update()
    )
    if row is None or row.consumed_at is not None or now >= row.expires_at:
        raise ApiError(400, "invalid_token", "This link is invalid or has expired.")
    row.consumed_at = now
    return row


async def verify_email(ctx: AppContext, session: AsyncSession, *, token: str) -> None:
    now = ctx.clock.now()
    row = await _consume(session, token, "verify_email", now)
    user = await session.get(User, row.user_id, with_for_update=True)
    assert user is not None
    if user.email_verified_at is None:
        user.email_verified_at = now
        user.updated_at = now
    await session.commit()


async def resend_verification(ctx: AppContext, session: AsyncSession, *, user: User) -> None:
    if user.email_verified_at is not None:
        return
    raw = await _email_token(session, user, "verify_email", ctx.clock.now(), VERIFY_TTL)
    await session.commit()
    await send_safely(ctx.mailer, _verify_mail(ctx, user, raw))


async def forgot_password(ctx: AppContext, session: AsyncSession, *, email: str) -> None:
    """Always succeeds from the caller's point of view (no account enumeration)."""
    now = ctx.clock.now()
    user = await session.scalar(select(User).where(User.email == normalise_email(email)))
    if user is None or user.account_status == "locked_out":
        return
    raw = await _email_token(session, user, "reset_password", now, RESET_TTL)
    await session.commit()
    link = f"{ctx.settings.cbg_auth_public_url}/reset-password#token={raw}"
    body = f"Hi {user.display_name},\n\nReset your CreateBeGreat password:\n{link}\n\nThis link expires in 1 hour. If you didn't ask for this, ignore this email."
    await send_safely(ctx.mailer, Mail(user.email, "Reset your CreateBeGreat password", body, "reset_password", raw))


async def reset_password(ctx: AppContext, session: AsyncSession, *, token: str, password: str) -> None:
    now = ctx.clock.now()
    row = await _consume(session, token, "reset_password", now)
    user = await session.get(User, row.user_id, with_for_update=True)
    assert user is not None
    user.password_hash = await ctx.passwords.hash(password)
    user.session_epoch += 1
    user.failed_login_count = 0
    user.login_throttle_until = None
    user.email_verified_at = user.email_verified_at or now  # they proved control of the inbox
    user.updated_at = now
    await revoke_all_sessions(session, user.id, now)
    await session.commit()
