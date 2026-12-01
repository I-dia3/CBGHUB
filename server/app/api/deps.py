"""Request dependencies. The customer and staff auth dependencies live in
separate modules and never import each other (spec §5.1)."""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.errors import ApiError
from app.security.tokens import constant_time_eq
from app.services.audit import RequestMeta

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CSRF_HEADER = "X-CBG-CSRF"


def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with get_ctx(request).sessionmaker() as session:
        yield session


def request_meta(request: Request) -> RequestMeta:
    return RequestMeta(
        ip=request.client.host if request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:512] or None,
        request_id=getattr(request.state, "request_id", None),
    )


def check_origin(request: Request, allowed: list[str]) -> None:
    origin = request.headers.get("origin")
    if not origin or origin not in allowed:
        raise ApiError(403, "bad_origin", "Request origin not allowed.")


def check_double_submit(request: Request, cookie_name: str) -> None:
    if not constant_time_eq(request.headers.get(CSRF_HEADER), request.cookies.get(cookie_name)):
        raise ApiError(403, "csrf_failed", "Security check failed. Reload the page and try again.")
