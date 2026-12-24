"""Who is syncing, and may they (spec §4.1)?

* Desktop: ``Authorization: Bearer <device access token>`` (15 min, own secret).
  Every request re-loads the device and user and re-runs ``evaluate()``.
* Web: the Phase 01 customer cookie session, plus CSRF/Origin on writes.

Entitlement gate (D-P4): entitled → read + write; ``paused`` (staff pause or
subscription ended) → read-only; frozen / locked_out / device_revoked /
app disabled → nothing.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import UNSAFE_METHODS, get_ctx, get_session
from app.api.v1.customer_deps import check_expected_user, current_customer, customer_csrf
from app.context import AppContext
from app.db.models import AppRegistry, LicensedDevice, User
from app.domain.entitlement import Entitlement, evaluate
from app.errors import ApiError
from app.security.device_jwt import InvalidDeviceToken, decode_device_access_token
from app.services.sync import Pusher


@dataclass(frozen=True, slots=True)
class SyncPrincipal:
    pusher: Pusher
    entitlement: Entitlement


def has_bearer(request: Request) -> bool:
    return request.headers.get("authorization", "")[:7].lower() == "bearer "


async def device_bearer(request: Request, ctx: AppContext, session: AsyncSession) -> tuple[User, LicensedDevice]:
    """The desktop's ``Authorization: Bearer <device access token>``: the account binding
    (``X-CBG-Expect-User``) is checked before the database, then the device, user and
    ``session_epoch`` are re-loaded on every request."""
    unauth = ApiError(401, "unauthenticated", "Sign in again from the app.")
    try:
        token = request.headers.get("authorization", "")[7:].strip()
        claims = decode_device_access_token(ctx.settings.cbg_jwt_secret_device, token, now=ctx.clock.now())
    except InvalidDeviceToken:
        raise unauth from None
    check_expected_user(request, claims.user_id)
    user = await session.get(User, claims.user_id)
    device = await session.get(LicensedDevice, claims.device_id)
    if user is None or device is None or device.user_id != user.id or user.session_epoch != claims.session_epoch:
        raise unauth
    return user, device


async def sync_principal(
    request: Request, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> SyncPrincipal:
    device: LicensedDevice | None = None
    if has_bearer(request):
        user, device = await device_bearer(request, ctx, session)
    else:
        principal = await current_customer(request, ctx, session)
        if request.method in UNSAFE_METHODS:
            customer_csrf(request, ctx)
        user = principal.user
    app = await session.get(AppRegistry, device.app_id if device else "branch")
    ent = evaluate(user, device, app, ctx.clock.now(), past_due_grace=ctx.past_due_grace)
    return SyncPrincipal(Pusher(user, device), ent)


@dataclass(frozen=True, slots=True)
class MePrincipal:
    user: User
    device: LicensedDevice | None


async def me_principal(
    request: Request, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> MePrincipal:
    """``GET /me`` (Branch Phase 15 P1): the desktop's device Bearer, or the web's cookie
    session exactly as before. Read-only, so no CSRF either way."""
    if has_bearer(request):
        user, device = await device_bearer(request, ctx, session)
        return MePrincipal(user, device)
    return MePrincipal((await current_customer(request, ctx, session)).user, None)


def _deny(ent: Entitlement) -> ApiError:
    return ApiError(403, ent.code or "denied", ent.message or "Access denied.", reason=ent.reason)


async def sync_read(p: SyncPrincipal = Depends(sync_principal)) -> SyncPrincipal:
    if not p.entitlement.entitled and p.entitlement.code != "paused":
        raise _deny(p.entitlement)
    return p


async def sync_write(p: SyncPrincipal = Depends(sync_principal)) -> SyncPrincipal:
    if not p.entitlement.entitled:
        raise _deny(p.entitlement)
    return p
