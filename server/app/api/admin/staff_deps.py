"""Staff-realm authentication. Reads ONLY the host-only ``__Host-cbg_staff``
cookie; never looks at customer cookies or the customer JWT secret."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import UNSAFE_METHODS, check_double_submit, check_origin, get_ctx, get_session
from app.config import Settings
from app.context import AppContext
from app.domain.rules import can
from app.errors import ApiError
from app.services.staff_auth import STAFF_COOKIE, STAFF_CSRF_COOKIE, StaffPrincipal, authenticate


def set_staff_cookies(response: Response, s: Settings, token: str, csrf: str) -> None:
    max_age = s.cbg_staff_session_absolute_hours * 3600
    # __Host- prefix: Secure, Path=/, and NO Domain -> host-only to the admin host.
    response.set_cookie(STAFF_COOKIE, token, httponly=True, secure=True, samesite="strict", path="/", max_age=max_age)
    response.set_cookie(
        STAFF_CSRF_COOKIE, csrf, httponly=False, secure=True, samesite="strict", path="/", max_age=max_age
    )


def clear_staff_cookies(response: Response) -> None:
    for name in (STAFF_COOKIE, STAFF_CSRF_COOKIE):
        response.delete_cookie(name, path="/", secure=True, samesite="strict")


def staff_csrf(request: Request, ctx: AppContext = Depends(get_ctx)) -> None:
    if request.method in UNSAFE_METHODS:
        allowed = [ctx.settings.cbg_admin_origin] if ctx.settings.cbg_admin_origin else []
        check_origin(request, allowed)
        if request.url.path != "/admin/v1/auth/login":
            check_double_submit(request, STAFF_CSRF_COOKIE)


async def current_staff(
    request: Request, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> StaffPrincipal:
    return await authenticate(ctx, session, request.cookies.get(STAFF_COOKIE))


def require(capability: str) -> Callable[..., StaffPrincipal]:
    def dep(principal: StaffPrincipal = Depends(current_staff)) -> StaffPrincipal:
        if not can(principal.staff.role, capability):
            raise ApiError(403, "forbidden", "Your role does not allow this action.")
        return principal

    return dep
