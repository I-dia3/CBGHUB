"""Device licensing: PKCE device-link, activation with atomic seat
enforcement, silent refresh with rotating device tokens, signed denials
(spec §4.2–4.3)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import branch_core
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import AppRegistry, DeviceAuthCode, LicensedDevice, User
from app.domain.entitlement import Entitlement, clamp_lease_expiry, evaluate
from app.domain.rules import seat_available
from app.errors import ApiError
from app.security.device_jwt import issue_device_access_token
from app.security.tokens import constant_time_eq, new_token, pkce_s256, token_hash

log = logging.getLogger("cbg.devices")

CODE_TTL = timedelta(seconds=120)


@dataclass(frozen=True, slots=True)
class LeaseGrant:
    lease: str
    device_token: str
    entitlement: Entitlement
    lease_key_id: str
    lease_expires_at: datetime
    device_id: uuid.UUID
    access_token: str = ""
    access_token_expires_at: datetime | None = None


def _lease_payload(ctx: AppContext, user: User, device_id_hash: str, app_id: str, issued_at: datetime) -> dict:
    return {
        "kid": ctx.settings.cbg_license_key_id,
        "jti": str(uuid.uuid4()),
        "user_id": str(user.id),
        "app_id": app_id,
        "device_id_hash": device_id_hash,
        "account_status": user.account_status,
        "subscription_status": user.subscription_status,
        "issued_at": issued_at,
    }


def issue_lease(ctx: AppContext, user: User, device_id_hash: str, app_id: str, now: datetime, expires: datetime) -> str:
    payload = _lease_payload(ctx, user, device_id_hash, app_id, now)
    payload["lease_expires_at"] = expires
    return branch_core.issue_device_license_lease(payload, ctx.license_seed)


def issue_notice(ctx: AppContext, user: User, device_id_hash: str, app_id: str, now: datetime) -> str:
    return branch_core.issue_denial_notice(_lease_payload(ctx, user, device_id_hash, app_id, now), ctx.license_seed)


def denial(ctx: AppContext, ent: Entitlement, user: User, device_id_hash: str, app_id: str, now: datetime) -> ApiError:
    return ApiError(
        403,
        ent.code or "denied",
        ent.message or "Access denied.",
        reason=ent.reason,
        notice=issue_notice(ctx, user, device_id_hash, app_id, now),
    )


async def _active_devices(session: AsyncSession, user_id: uuid.UUID, app_id: str) -> list[LicensedDevice]:
    return list(
        (
            await session.scalars(
                select(LicensedDevice)
                .where(LicensedDevice.user_id == user_id, LicensedDevice.app_id == app_id, LicensedDevice.status == "active")
                .order_by(LicensedDevice.activated_at)
            )
        ).all()
    )


def _seat_error(devices: list[LicensedDevice]) -> ApiError:
    return ApiError(
        409,
        "seat_limit_reached",
        "All device seats on this account are in use. Contact support to free a seat.",
        devices=[
            {
                "device_name": d.device_name,
                "platform": d.platform,
                "last_seen_at": d.last_seen_at.isoformat() if d.last_seen_at else None,
            }
            for d in devices
        ],
    )


def _with_query(uri: str, params: dict[str, str]) -> str:
    return f"{uri}{'&' if '?' in uri else '?'}{urlencode(params)}"


async def _app(session: AsyncSession, app_id: str) -> AppRegistry:
    app = await session.get(AppRegistry, app_id)
    if app is None:
        raise ApiError(400, "invalid_app", "Unknown app.")
    return app


def _require_verified(ctx: AppContext, user: User) -> None:
    if ctx.settings.cbg_require_verified_email_for_devices and user.email_verified_at is None:
        raise ApiError(403, "email_unverified", "Confirm your email address before linking a device.")


async def authorize(
    ctx: AppContext,
    session: AsyncSession,
    user: User,
    *,
    app_id: str,
    redirect_uri: str,
    code_challenge: str,
    device_id_hash: str,
    device_name: str,
    platform: str,
    state: str,
) -> str:
    """Browser step: validate, run a NON-binding seat pre-check, mint a code."""
    now = ctx.clock.now()
    app = await _app(session, app_id)
    if redirect_uri not in app.allowed_redirect_uris:  # exact match: no open redirects
        raise ApiError(400, "invalid_redirect_uri", "This redirect address is not allowed for this app.")
    _require_verified(ctx, user)
    device = await session.scalar(
        select(LicensedDevice).where(
            LicensedDevice.user_id == user.id,
            LicensedDevice.app_id == app_id,
            LicensedDevice.device_id_hash == device_id_hash,
        )
    )
    ent = evaluate(user, device, app, now, past_due_grace=ctx.past_due_grace)
    if not ent.entitled:
        raise ApiError(403, ent.code or "denied", ent.message or "Access denied.", reason=ent.reason)
    if device is None:
        active = await _active_devices(session, user.id, app_id)
        if not seat_available(len(active), user.device_seat_limit):
            raise _seat_error(active)
    code = new_token()
    session.add(
        DeviceAuthCode(
            code_hash=token_hash(code),
            user_id=user.id,
            app_id=app_id,
            code_challenge=code_challenge,
            device_id_hash=device_id_hash,
            device_name=device_name,
            platform=platform,
            redirect_uri=redirect_uri,
            created_at=now,
            expires_at=now + CODE_TTL,
        )
    )
    await session.commit()
    return _with_query(redirect_uri, {"code": code, "state": state})


def _rotate_token(device: LicensedDevice, now: datetime, *, via_prev: bool) -> str:
    token = new_token()
    if via_prev:
        # Retry after a lost response: replace the never-received current token,
        # keep the previous one's original grace window.
        device.device_token_hash = token_hash(token)
    else:
        device.prev_device_token_hash = device.device_token_hash
        device.device_token_hash = token_hash(token)
        device.device_token_rotated_at = now
    return token


def _grant(
    ctx: AppContext, user: User, device: LicensedDevice, app: AppRegistry, ent: Entitlement, now: datetime, token: str
) -> LeaseGrant:
    expires = clamp_lease_expiry(now, app.lease_ttl_days, ent)
    if int(expires.timestamp()) <= int(now.timestamp()):  # entitlement ends within this second
        raise denial(ctx, Entitlement(False, "paused", "subscription_ended", "Your subscription or trial has ended."), user, device.device_id_hash, app.app_id, now)
    lease = issue_lease(ctx, user, device.device_id_hash, app.app_id, now, expires)
    device.last_seen_at = now
    device.lease_expires_at = expires
    access, access_exp = issue_device_access_token(
        ctx.settings.cbg_jwt_secret_device,
        user_id=user.id,
        device_id=device.id,
        session_epoch=user.session_epoch,
        now=now,
        ttl_seconds=ctx.settings.cbg_device_access_token_ttl_seconds,
    )
    return LeaseGrant(
        lease, token, ent, ctx.settings.cbg_license_key_id, expires, device.id, access,
        datetime.fromtimestamp(access_exp, UTC),
    )


async def activate(
    ctx: AppContext, session: AsyncSession, *, code: str, code_verifier: str, device_id_hash: str
) -> LeaseGrant:
    now = ctx.clock.now()
    row = await session.scalar(
        select(DeviceAuthCode).where(DeviceAuthCode.code_hash == token_hash(code)).with_for_update()
    )
    invalid = ApiError(400, "invalid_grant", "This sign-in link is invalid or expired. Start again from the app.")
    if row is None:
        raise invalid
    if row.consumed_at is not None or now >= row.expires_at:
        raise invalid
    row.consumed_at = now  # single use, even if the checks below fail
    if not (
        constant_time_eq(pkce_s256(code_verifier), row.code_challenge)
        and constant_time_eq(device_id_hash, row.device_id_hash)
    ):
        await session.commit()
        raise invalid

    # ONE transaction from here: lock the user row FIRST so concurrent
    # activations serialise and can't both take the last seat.
    user = await session.scalar(select(User).where(User.id == row.user_id).with_for_update())
    assert user is not None
    app = await _app(session, row.app_id)
    device = await session.scalar(
        select(LicensedDevice)
        .where(
            LicensedDevice.user_id == user.id,
            LicensedDevice.app_id == app.app_id,
            LicensedDevice.device_id_hash == device_id_hash,
        )
        .with_for_update()
    )
    try:
        _require_verified(ctx, user)
    except ApiError:
        await session.commit()
        raise
    ent = evaluate(user, device, app, now, past_due_grace=ctx.past_due_grace)
    if not ent.entitled:
        err = denial(ctx, ent, user, device_id_hash, app.app_id, now)
        await session.commit()
        raise err
    if device is None:
        active = await _active_devices(session, user.id, app.app_id)
        if not seat_available(len(active), user.device_seat_limit):
            err = _seat_error(active)
            await session.commit()
            raise err
        device = LicensedDevice(
            id=uuid.uuid4(),
            user_id=user.id,
            app_id=app.app_id,
            device_id_hash=device_id_hash,
            device_name=row.device_name,
            platform=row.platform,
            status="active",
            activated_at=now,
        )
        session.add(device)
    else:  # same machine re-linking (reinstall): reuse its row and seat
        device.device_name = row.device_name
        device.platform = row.platform
    token = _rotate_token(device, now, via_prev=False)
    grant = _grant(ctx, user, device, app, ent, now, token)
    await session.commit()
    return grant


async def refresh(
    ctx: AppContext, session: AsyncSession, *, device_token: str, device_id_hash: str, app_id: str
) -> LeaseGrant:
    now = ctx.clock.now()
    h = token_hash(device_token)
    invalid = ApiError(401, "device_token_invalid", "This device needs to be linked again.")

    # Find the device without locking to learn its user, then lock user -> device
    # (same order as activation and staff actions, so no deadlocks).
    found = await session.scalar(select(LicensedDevice.id).where(LicensedDevice.device_token_hash == h))
    via_prev = False
    if found is None:
        found = await session.scalar(select(LicensedDevice.id).where(LicensedDevice.prev_device_token_hash == h))
        via_prev = found is not None
    if found is None:
        raise invalid
    user_id = await session.scalar(select(LicensedDevice.user_id).where(LicensedDevice.id == found))
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    device = await session.scalar(select(LicensedDevice).where(LicensedDevice.id == found).with_for_update())
    assert user is not None and device is not None
    current_ok = device.device_token_hash == h
    prev_ok = (
        device.prev_device_token_hash == h
        and device.device_token_rotated_at is not None
        and now - device.device_token_rotated_at <= timedelta(seconds=ctx.settings.cbg_device_token_grace_seconds)
    )
    if not (current_ok or prev_ok):
        if device.prev_device_token_hash == h:
            log.warning("security.device_token_reuse device=%s user=%s", device.id, device.user_id)
        raise invalid
    via_prev = not current_ok
    if not (constant_time_eq(device.device_id_hash, device_id_hash) and device.app_id == app_id):
        log.warning("security.device_binding_mismatch device=%s", device.id)
        raise invalid
    app = await _app(session, device.app_id)
    ent = evaluate(user, device, app, now, past_due_grace=ctx.past_due_grace)
    if not ent.entitled:
        device.last_seen_at = now
        err = denial(ctx, ent, user, device.device_id_hash, app.app_id, now)
        await session.commit()
        raise err
    token = _rotate_token(device, now, via_prev=via_prev)
    grant = _grant(ctx, user, device, app, ent, now, token)
    await session.commit()
    return grant


async def active_seat_count(session: AsyncSession, user_id: uuid.UUID, app_id: str) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(LicensedDevice)
            .where(LicensedDevice.user_id == user_id, LicensedDevice.app_id == app_id, LicensedDevice.status == "active")
        )
        or 0
    )
