"""Creators' Hub (Phase 05 §2): the public app catalogue and device self-service unlink."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import AppRegistry, DeviceUnlink, LicensedDevice, User
from app.errors import ApiError
from app.services import audit
from app.services.audit import Actor, RequestMeta

WINDOW = timedelta(days=30)


async def apps(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (await session.scalars(
        select(AppRegistry).where(AppRegistry.availability.in_(("live", "coming_soon")))
        .order_by(AppRegistry.sort_order, AppRegistry.app_id))).all()
    return [{
        "app_id": a.app_id, "name": a.display_name, "tagline": a.tagline, "icon": a.icon,
        "availability": a.availability,
        "launch_url": a.launch_url if a.availability == "live" and a.status == "active" else None,
        "available": a.availability == "live" and a.status == "active",
    } for a in rows]


async def unlink_device(
    ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, device_id: uuid.UUID, password: str, meta: RequestMeta,
) -> LicensedDevice:
    """The owner removes a lost or old device (D5-6): password, ≤ 2 per 30 days per app, audited.
    The device's next refresh gets the signed `device_revoked` denial; an offline device keeps
    working until its current lease expires (Phase 01 design)."""
    now = ctx.clock.now()
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    assert user is not None
    if not await ctx.passwords.verify(user.password_hash, password):
        raise ApiError(403, "invalid_password", "That password is not correct.")
    device = await session.scalar(select(LicensedDevice).where(
        LicensedDevice.id == device_id, LicensedDevice.user_id == user.id).with_for_update())
    if device is None:
        raise ApiError(404, "not_found", "Device not found.")
    if device.status != "active":
        raise ApiError(409, "invalid_transition", "This device is already removed.")
    recent = (await session.scalars(select(DeviceUnlink.created_at).where(
        DeviceUnlink.user_id == user.id, DeviceUnlink.app_id == device.app_id,
        DeviceUnlink.created_at >= now - WINDOW).order_by(DeviceUnlink.created_at))).all()
    if len(recent) >= ctx.settings.cbg_unlinks_per_30_days:
        retry = int((recent[0] + WINDOW - now).total_seconds()) + 1
        raise ApiError(429, "unlink_limit",
                       "You've removed devices twice in the last 30 days. Contact support to free another seat.",
                       retry_after=max(1, retry))
    device.status, device.revoked_at, device.prev_device_token_hash = "revoked", now, None
    user.version += 1
    user.updated_at = now
    session.add(DeviceUnlink(id=uuid.uuid4(), user_id=user.id, device_id=device.id, app_id=device.app_id,
                             created_at=now))
    await audit.append(
        session, now=now, actor=Actor(None, f"customer:{user.id}", None), category="device",
        action="device.unlink", reason="Unlinked by the account owner", meta=meta, target_type="device",
        target_user_id=user.id, target_device_id=device.id, before={"status": "active"},
        after={"status": "revoked", "version": user.version},
    )
    await session.commit()
    return device


async def unlinks_left(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, app_id: str = "branch") -> int:
    used = int(await session.scalar(select(func.count()).select_from(DeviceUnlink).where(
        DeviceUnlink.user_id == user_id, DeviceUnlink.app_id == app_id,
        DeviceUnlink.created_at >= ctx.clock.now() - WINDOW)) or 0)
    return max(0, ctx.settings.cbg_unlinks_per_30_days - used)
