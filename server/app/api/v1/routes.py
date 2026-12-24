"""Customer API (/api/v1/*), well-known keys, health."""

from __future__ import annotations

import base64

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_ctx, get_session, request_meta
from app.api.schemas import (
    ActivateIn,
    AuthOut,
    AuthorizeIn,
    AuthorizeOut,
    DeviceOut,
    EntitlementOut,
    ForgotIn,
    LeaseOut,
    LicenseKey,
    LicenseKeysOut,
    LoginIn,
    MeOut,
    MePatchIn,
    RefreshIn,
    RegisterIn,
    ResetIn,
    StampOut,
    TokenIn,
    UserOut,
)
from app.api.v1.customer_deps import (
    EXPECT_USER_HEADER,
    REFRESH_COOKIE,
    CustomerPrincipal,
    check_expected_user,
    clear_customer_cookies,
    current_customer,
    customer_csrf,
    customer_origin_guard,
    set_customer_cookies,
)
from app.api.v1.sync_deps import MePrincipal, me_principal
from app.context import AppContext
from app.db.models import AppRegistry, AuthSession, CreatorStamp, LicensedDevice, User
from app.domain.entitlement import Entitlement, evaluate
from app.errors import ApiError
from app.security.return_to import safe_return_to
from app.security.tokens import token_hash
from app.services import customer_auth, devices
from app.services.devices import LeaseGrant

router = APIRouter()
auth = APIRouter(prefix="/api/v1/auth", tags=["auth"])
api = APIRouter(prefix="/api/v1", tags=["account"])
device = APIRouter(prefix="/api/v1/device", tags=["device"])


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def user_out(u: User) -> UserOut:
    return UserOut(
        id=u.id,
        email=u.email,
        email_verified=u.email_verified_at is not None,
        display_name=u.display_name,
        account_status=u.account_status,
        subscription_status=u.subscription_status,
        trial_ends_at=u.trial_ends_at,
        past_due_since=u.past_due_since,
        story_cloud_quota=u.story_cloud_quota,
        device_seat_limit=u.device_seat_limit,
        created_at=u.created_at,
    )


def stamp_out(s: CreatorStamp | None) -> StampOut | None:
    if s is None:
        return None
    return StampOut(creator_stamp_id=s.creator_stamp_id, pen_name=s.pen_name, public_key=b64u(s.public_key))


def ent_out(e: Entitlement) -> EntitlementOut:
    return EntitlementOut(**e.as_dict())  # type: ignore[arg-type]


def device_out(d: LicensedDevice) -> DeviceOut:
    return DeviceOut(
        id=d.id,
        app_id=d.app_id,
        device_name=d.device_name,
        platform=d.platform,
        status=d.status,
        activated_at=d.activated_at,
        last_seen_at=d.last_seen_at,
        lease_expires_at=d.lease_expires_at,
        revoked_at=d.revoked_at,
    )


def lease_out(g: LeaseGrant) -> LeaseOut:
    return LeaseOut(
        lease=g.lease,
        device_token=g.device_token,
        lease_key_id=g.lease_key_id,
        lease_expires_at=g.lease_expires_at,
        entitlement=ent_out(g.entitlement),
        access_token=g.access_token,
        access_token_expires_at=g.access_token_expires_at,  # type: ignore[arg-type]
    )


async def _stamp(session: AsyncSession, user: User) -> CreatorStamp | None:
    return await session.scalar(select(CreatorStamp).where(CreatorStamp.user_id == user.id))


def _user_entitlement(ctx: AppContext, user: User) -> Entitlement:
    return evaluate(user, None, None, ctx.clock.now(), past_due_grace=ctx.past_due_grace)


async def _entitlement_for(
    ctx: AppContext, session: AsyncSession, user: User, device: LicensedDevice | None
) -> Entitlement:
    """With a device (the desktop's Bearer), the device and its app count too, so a revoked
    device or a disabled app shows in ``/me`` as it does on sync."""
    if device is None:
        return _user_entitlement(ctx, user)
    app = await session.get(AppRegistry, device.app_id)
    return evaluate(user, device, app, ctx.clock.now(), past_due_grace=ctx.past_due_grace)


# ---------------------------------------------------------------- auth ------


@auth.post("/register", status_code=201, response_model=AuthOut, dependencies=[Depends(customer_origin_guard)])
async def register(
    body: RegisterIn,
    request: Request,
    response: Response,
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AuthOut:
    user, stamp, tokens = await customer_auth.register(
        ctx, session, email=body.email, password=body.password, display_name=body.display_name, meta=request_meta(request)
    )
    set_customer_cookies(response, ctx.settings, tokens)
    return AuthOut(
        user=user_out(user),
        creator_stamp=stamp_out(stamp),
        entitlement=ent_out(_user_entitlement(ctx, user)),
        return_to=safe_return_to(body.return_to, ctx.settings.allowed_origins),
    )


@auth.post("/login", response_model=AuthOut, dependencies=[Depends(customer_origin_guard)])
async def login(
    body: LoginIn,
    request: Request,
    response: Response,
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AuthOut:
    user, tokens = await customer_auth.login(
        ctx, session, email=body.email, password=body.password, meta=request_meta(request)
    )
    set_customer_cookies(response, ctx.settings, tokens)
    return AuthOut(
        user=user_out(user),
        creator_stamp=stamp_out(await _stamp(session, user)),
        entitlement=ent_out(_user_entitlement(ctx, user)),
        return_to=safe_return_to(body.return_to, ctx.settings.allowed_origins),
    )


@auth.post("/refresh", response_model=AuthOut, dependencies=[Depends(customer_csrf)])
async def refresh(
    request: Request, response: Response, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> AuthOut:
    rt = request.cookies.get(REFRESH_COOKIE)
    if rt and request.headers.get(EXPECT_USER_HEADER) is not None:
        # Read-only look-up: a refresh for another account is refused before rotation.
        owner = await session.scalar(select(AuthSession.user_id).where(AuthSession.refresh_token_hash == token_hash(rt)))
        if owner is not None:
            check_expected_user(request, owner)
    try:
        user, tokens = await customer_auth.refresh(ctx, session, refresh_token=rt)
    except ApiError:
        clear_customer_cookies(response, ctx.settings)
        raise
    set_customer_cookies(response, ctx.settings, tokens)
    return AuthOut(
        user=user_out(user),
        creator_stamp=stamp_out(await _stamp(session, user)),
        entitlement=ent_out(_user_entitlement(ctx, user)),
    )


@auth.post("/logout", status_code=204, dependencies=[Depends(customer_csrf)])
async def logout(
    request: Request, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> Response:
    rt = request.cookies.get(REFRESH_COOKIE)
    if rt:
        sid = await session.scalar(select(AuthSession.id).where(AuthSession.refresh_token_hash == token_hash(rt)))
        if sid is not None:
            await customer_auth.logout(ctx, session, session_id=sid)
    response = Response(status_code=204)
    clear_customer_cookies(response, ctx.settings)
    return response


@auth.post("/email/verify", status_code=204, dependencies=[Depends(customer_origin_guard)])
async def verify_email(
    body: TokenIn, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> Response:
    await customer_auth.verify_email(ctx, session, token=body.token)
    return Response(status_code=204)


@auth.post("/email/resend", status_code=202, dependencies=[Depends(customer_csrf)])
async def resend_verification(
    principal: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await customer_auth.resend_verification(ctx, session, user=principal.user)
    return Response(status_code=202)


@auth.post("/password/forgot", status_code=202, dependencies=[Depends(customer_origin_guard)])
async def forgot_password(
    body: ForgotIn, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> Response:
    await customer_auth.forgot_password(ctx, session, email=body.email)
    return Response(status_code=202)


@auth.post("/password/reset", status_code=204, dependencies=[Depends(customer_origin_guard)])
async def reset_password(
    body: ResetIn, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> Response:
    await customer_auth.reset_password(ctx, session, token=body.token, password=body.password)
    return Response(status_code=204)


@auth.get("/oauth/{provider}/start", include_in_schema=False)
@auth.get("/oauth/{provider}/callback", include_in_schema=False)
async def oauth_flagged(provider: str, ctx: AppContext = Depends(get_ctx)) -> Response:
    """OAuth2 (D4): schema + provider seam ship now; routes stay dark until
    client ids exist and ``CBG_OAUTH_ENABLED`` is set."""
    if not ctx.settings.cbg_oauth_enabled:
        raise ApiError(404, "not_found", "Not found.")
    from app.services.oauth import get_provider

    get_provider(provider)  # raises 404 for unknown / 501 for unconfigured providers
    raise ApiError(501, "not_implemented", "OAuth sign-in is not available yet.")


# ------------------------------------------------------------------ me ------


async def _me(ctx: AppContext, session: AsyncSession, user: User, device: LicensedDevice | None = None) -> MeOut:
    devs = (
        await session.scalars(
            select(LicensedDevice).where(LicensedDevice.user_id == user.id).order_by(LicensedDevice.activated_at)
        )
    ).all()
    return MeOut(
        user=user_out(user),
        creator_stamp=stamp_out(await _stamp(session, user)),
        entitlement=ent_out(await _entitlement_for(ctx, session, user, device)),
        devices=[device_out(d) for d in devs],
        support_email=ctx.settings.cbg_support_email,
    )


@api.get("/me", response_model=MeOut)
async def me(
    principal: MePrincipal = Depends(me_principal),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> MeOut:
    # Branch Phase 15 P1: the desktop's device Bearer as well as the web's cookie session
    return await _me(ctx, session, principal.user, principal.device)


@api.patch("/me", response_model=MeOut, dependencies=[Depends(customer_csrf)])
async def patch_me(
    body: MePatchIn,
    principal: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> MeOut:
    user = await session.get(User, principal.user.id, with_for_update=True)
    assert user is not None
    if body.display_name is not None:
        user.display_name = body.display_name
        user.updated_at = ctx.clock.now()
    if body.pen_name is not None:
        stamp = await _stamp(session, user)
        if stamp is not None:
            stamp.pen_name = body.pen_name  # the only mutable stamp column
    await session.commit()
    return await _me(ctx, session, user)


# --------------------------------------------------------------- device -----


@device.post("/authorize", response_model=AuthorizeOut, dependencies=[Depends(customer_csrf)])
async def device_authorize(
    body: AuthorizeIn,
    principal: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AuthorizeOut:
    user = await session.get(User, principal.user.id)
    assert user is not None
    redirect_to = await devices.authorize(
        ctx,
        session,
        user,
        app_id=body.app_id,
        redirect_uri=body.redirect_uri,
        code_challenge=body.code_challenge,
        device_id_hash=body.device_id_hash,
        device_name=body.device_name,
        platform=body.platform,
        state=body.state,
    )
    return AuthorizeOut(redirect_to=redirect_to)


@device.post("/activate", response_model=LeaseOut)
async def device_activate(
    body: ActivateIn, response: Response, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> LeaseOut:
    """Desktop step (no cookies): PKCE code exchange -> lease + device token."""
    response.headers["Cache-Control"] = "no-store"
    grant = await devices.activate(
        ctx, session, code=body.code, code_verifier=body.code_verifier, device_id_hash=body.device_id_hash
    )
    return lease_out(grant)


@device.post("/refresh", response_model=LeaseOut)
async def device_refresh(
    body: RefreshIn, response: Response, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> LeaseOut:
    """Silent refresh (no cookies): rotating device_token -> new rolling lease."""
    response.headers["Cache-Control"] = "no-store"
    grant = await devices.refresh(
        ctx, session, device_token=body.device_token, device_id_hash=body.device_id_hash, app_id=body.app_id
    )
    return lease_out(grant)


# ---------------------------------------------------------- well-known ------


@router.get("/.well-known/cbg-license-keys.json", response_model=LicenseKeysOut, tags=["meta"])
async def license_keys(response: Response, ctx: AppContext = Depends(get_ctx)) -> LicenseKeysOut:
    response.headers["Cache-Control"] = "public, max-age=3600"
    keys = [LicenseKey(kid=ctx.settings.cbg_license_key_id, alg="Ed25519", public_key=b64u(ctx.license_public_key))]
    for entry in filter(None, (e.strip() for e in ctx.settings.cbg_license_retired_keys.split(","))):
        kid, _, rest = entry.partition("=")
        pk, *window = rest.split(";")
        keys.append(
            LicenseKey(
                kid=kid,
                alg="Ed25519",
                public_key=pk,
                not_before=window[0] if len(window) > 0 and window[0] else None,
                not_after=window[1] if len(window) > 1 and window[1] else None,
            )
        )
    return LicenseKeysOut(keys=keys)


@router.get("/healthz", tags=["meta"])
async def healthz(session: AsyncSession = Depends(get_session)) -> dict[str, str]:
    await session.execute(text("SELECT 1"))
    return {"status": "ok"}


router.include_router(auth)
router.include_router(api)
router.include_router(device)
