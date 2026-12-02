"""Phase 05 customer routes: app catalogue, billing, Stripe webhooks, device unlink."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_ctx, get_session, request_meta
from app.api.schemas import Req
from app.api.v1.customer_deps import CustomerPrincipal, current_customer, customer_csrf
from app.context import AppContext
from app.errors import ApiError
from app.services import billing, hub
from app.services.audit import RequestMeta
from app.services.stripe_client import BadSignature, verify

router = APIRouter()


class AppOut(BaseModel):
    app_id: str
    name: str
    tagline: str
    icon: str | None
    availability: Literal["live", "coming_soon"]
    launch_url: str | None
    available: bool


class AppsOut(BaseModel):
    apps: list[AppOut]


class PlanOut(BaseModel):
    key: str
    label: str
    story_cloud_quota: int
    device_seat_limit: int


class PlansOut(BaseModel):
    plans: list[PlanOut]


class SubscriptionOut(BaseModel):
    enabled: bool
    managed_by: Literal["billing", "staff"]
    subscription_status: str
    plan_key: str | None
    plan_label: str | None
    stripe_status: str | None
    current_period_end: datetime | None
    cancel_at_period_end: bool
    has_billing_account: bool
    plans: list[PlanOut]
    unlinks_left: int


class CheckoutIn(Req):
    plan: Annotated[str, StringConstraints(min_length=1, max_length=64)]


class UrlOut(BaseModel):
    url: str


class UnlinkIn(Req):
    password: Annotated[str, StringConstraints(min_length=1, max_length=1024)]


class UnlinkOut(BaseModel):
    device_id: uuid.UUID
    status: str
    unlinks_left: int


class WebhookOut(BaseModel):
    received: bool
    status: str


@router.get("/api/v1/apps", response_model=AppsOut, tags=["hub"])
async def list_apps(response: Response, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Public app catalogue for the Creators' Hub (live and coming-soon apps only)."""
    response.headers["Cache-Control"] = "public, max-age=300"
    return {"apps": await hub.apps(session)}


@router.get("/api/v1/billing/plans", response_model=PlansOut, tags=["billing"])
async def list_plans(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    """Plans and their limits (prices live in Stripe)."""
    return {"plans": billing.plans(ctx.settings)}


@router.get("/api/v1/billing/subscription", response_model=SubscriptionOut, tags=["billing"])
async def subscription(
    p: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    out = await billing.subscription_view(ctx, session, p.user)
    out["unlinks_left"] = await hub.unlinks_left(ctx, session, p.user.id)
    return out


@router.post("/api/v1/billing/checkout", response_model=UrlOut, tags=["billing"], dependencies=[Depends(customer_csrf)])
async def checkout(
    body: CheckoutIn,
    p: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> UrlOut:
    """A Stripe Checkout session for a plan; the browser goes to the returned URL."""
    return UrlOut(url=await billing.checkout(ctx, session, p.user, body.plan))


@router.post("/api/v1/billing/portal", response_model=UrlOut, tags=["billing"], dependencies=[Depends(customer_csrf)])
async def portal(
    p: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> UrlOut:
    """A Stripe Customer Portal session (change plan, payment method, cancel, invoices)."""
    return UrlOut(url=await billing.portal(ctx, session, p.user))


@router.post("/api/v1/billing/webhooks/stripe", response_model=WebhookOut, tags=["billing"])
async def stripe_webhook(
    request: Request, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Signed Stripe events (v1 signature over the raw body), processed once and order-safe."""
    raw = await request.body()
    s = ctx.settings
    try:
        event = verify(raw, request.headers.get("stripe-signature"),
                       [s.cbg_stripe_webhook_secret, s.cbg_stripe_webhook_secret_previous],
                       ctx.clock.now().timestamp(),
                       s.cbg_stripe_webhook_tolerance_seconds)
    except BadSignature:
        raise ApiError(400, "invalid_signature", "Invalid signature.") from None
    return {"received": True, "status": await billing.handle_event(ctx, session, event)}


@router.post("/api/v1/me/devices/{device_id}/unlink", response_model=UnlinkOut, tags=["account"],
             dependencies=[Depends(customer_csrf)])
async def unlink(
    device_id: uuid.UUID,
    body: UnlinkIn,
    p: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
    meta: RequestMeta = Depends(request_meta),
) -> UnlinkOut:
    """Remove a lost or old device (password, at most 2 per 30 days, audited)."""
    d = await hub.unlink_device(ctx, session, p.user.id, device_id, body.password, meta)
    return UnlinkOut(device_id=d.id, status=d.status, unlinks_left=await hub.unlinks_left(ctx, session, p.user.id, d.app_id))
