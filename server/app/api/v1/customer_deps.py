"""Customer-realm authentication. Reads ONLY the customer cookies and the
customer JWT secret; knows nothing about staff."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import UNSAFE_METHODS, check_double_submit, check_origin, get_ctx, get_session
from app.config import Settings
from app.context import AppContext
from app.db.models import AuthSession, User
from app.errors import ApiError
from app.security.customer_jwt import InvalidAccessToken, decode_access_token
from app.services.customer_auth import IssuedTokens

ACCESS_COOKIE = "cbg_at"
REFRESH_COOKIE = "cbg_rt"
CSRF_COOKIE = "cbg_csrf"
REFRESH_PATH = "/api/v1/auth"


@dataclass(frozen=True, slots=True)
class CustomerPrincipal:
    user: User
    session: AuthSession


def set_customer_cookies(response: Response, s: Settings, tokens: IssuedTokens) -> None:
    domain = s.cbg_cookie_domain or None
    common = {"secure": s.cbg_cookie_secure, "samesite": "lax", "domain": domain}
    response.set_cookie(
        ACCESS_COOKIE, tokens.access, httponly=True, path="/", max_age=s.cbg_access_token_ttl_seconds, **common
    )
    response.set_cookie(
        REFRESH_COOKIE,
        tokens.refresh,
        httponly=True,
        path=REFRESH_PATH,
        max_age=s.cbg_refresh_token_ttl_days * 86400,
        **common,
    )
    # JS-readable on purpose: double-submit CSRF token.
    response.set_cookie(
        CSRF_COOKIE, tokens.csrf, httponly=False, path="/", max_age=s.cbg_refresh_token_ttl_days * 86400, **common
    )


def clear_customer_cookies(response: Response, s: Settings) -> None:
    domain = s.cbg_cookie_domain or None
    for name, path in ((ACCESS_COOKIE, "/"), (REFRESH_COOKIE, REFRESH_PATH), (CSRF_COOKIE, "/")):
        response.delete_cookie(name, path=path, domain=domain, secure=s.cbg_cookie_secure, samesite="lax")


def customer_origin_guard(request: Request, ctx: AppContext = Depends(get_ctx)) -> None:
    """Origin allow-list on every unsafe customer request (incl. login CSRF)."""
    if request.method in UNSAFE_METHODS:
        check_origin(request, ctx.settings.allowed_origins)


def customer_csrf(request: Request, ctx: AppContext = Depends(get_ctx)) -> None:
    """Cookie-authenticated unsafe requests: allow-listed Origin AND X-CBG-CSRF == cbg_csrf."""
    if request.method in UNSAFE_METHODS:
        check_origin(request, ctx.settings.allowed_origins)
        check_double_submit(request, CSRF_COOKIE)


async def current_customer(
    request: Request, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> CustomerPrincipal:
    unauth = ApiError(401, "unauthenticated", "Please sign in.")
    token = request.cookies.get(ACCESS_COOKIE)
    if not token:
        raise unauth
    try:
        claims = decode_access_token(ctx.settings.cbg_jwt_secret_customer, token, now=ctx.clock.now())
    except InvalidAccessToken:
        raise unauth from None
    row = (
        await session.execute(
            select(User, AuthSession)
            .join(AuthSession, AuthSession.user_id == User.id)
            .where(User.id == claims.user_id, AuthSession.id == claims.session_id)
        )
    ).first()
    if row is None:
        raise unauth
    user, sess = row
    now = ctx.clock.now()
    # session_epoch + revocation make freeze/lock-out effective on the very next request.
    if sess.revoked_at is not None or now >= sess.expires_at or user.session_epoch != claims.session_epoch:
        raise unauth
    if user.account_status == "locked_out":
        raise unauth
    return CustomerPrincipal(user, sess)
