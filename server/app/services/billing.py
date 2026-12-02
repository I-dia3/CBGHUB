"""Stripe billing (Phase 05 §3).

Webhooks only write the Phase 01 facts (`subscription_status`, `past_due_since`,
`trial_ends_at`, plan limits); `evaluate()` keeps deciding access everywhere.

* Signed or ignored: v1 signature over the raw body, 5-minute tolerance,
  current + previous secret.
* Once: `billing_events.stripe_event_id` is the primary key (replay → no-op).
* Order-safe: per subscription, an event older than the last applied one is `stale`.
* Staff intent wins: `comped` users are never changed (`skipped_comped`), staff
  limit overrides survive plan changes, account status is never touched.
* Never destructive: limits only change numbers; existing projects and devices keep working.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Plan, Settings
from app.context import AppContext
from app.db.models import BillingCustomer, BillingEvent, Subscription, User
from app.errors import ApiError
from app.services import audit
from app.services.audit import Actor, RequestMeta
from app.services.stripe_client import BillingUnavailable

log = logging.getLogger("cbg.billing")

SYSTEM = Actor(None, "system:stripe", None)
STATUS_MAP = {
    "trialing": "trial",
    "active": "active",
    "past_due": "past_due",
    "unpaid": "past_due",
    "canceled": "canceled",
    "incomplete_expired": "canceled",
    "paused": "canceled",
}
LIVE = ("trialing", "active", "past_due", "unpaid")
HANDLED = {
    "checkout.session.completed", "customer.subscription.created", "customer.subscription.updated",
    "customer.subscription.deleted", "invoice.paid", "invoice.payment_failed", "customer.deleted",
}


def _ts(v: Any) -> datetime | None:
    return datetime.fromtimestamp(int(v), UTC) if isinstance(v, (int, float)) and v else None


def plan_for_price(settings: Settings, price_id: str | None) -> Plan | None:
    return next((p for p in settings.billing_plans.values() if p.price_id == price_id), None)


def _price_of(sub: dict[str, Any]) -> str | None:
    items = ((sub.get("items") or {}).get("data") or [{}])
    return ((items[0] or {}).get("price") or {}).get("id")


def _period_end(sub: dict[str, Any]) -> datetime | None:
    # Newer API versions carry the period on the subscription item.
    items = ((sub.get("items") or {}).get("data") or [{}])
    return _ts(sub.get("current_period_end") or (items[0] or {}).get("current_period_end"))


def effective_limits(settings: Settings, user: User, plan: Plan | None, status: str) -> tuple[int, int]:
    """Plan limits while the plan is live, defaults otherwise; staff overrides always win (D5-5, D5-7)."""
    if plan is not None and status in ("trial", "active", "past_due"):
        quota, seats = plan.story_cloud_quota, plan.device_seat_limit
    else:
        quota, seats = settings.cbg_default_story_cloud_quota, settings.cbg_default_device_seat_limit
    if user.story_cloud_quota_override is not None:
        quota = user.story_cloud_quota_override
    if user.device_seat_limit_override is not None:
        seats = user.device_seat_limit_override
    return quota, seats


async def _audit_change(session: AsyncSession, now: datetime, user: User, before: dict[str, Any],
                        after: dict[str, Any], reason: str, actor: Actor = SYSTEM) -> None:
    user.version += 1
    user.updated_at = now
    await audit.append(session, now=now, actor=actor, category="entitlement", action="billing.sync", reason=reason,
                       meta=RequestMeta(), target_type="user", target_user_id=user.id, before=before,
                       after={**after, "version": user.version})


async def _set(session: AsyncSession, now: datetime, user: User, changes: dict[str, Any], reason: str) -> bool:
    before, after = {}, {}
    for k, v in changes.items():
        if getattr(user, k) != v:
            before[k], after[k] = getattr(user, k), v
            setattr(user, k, v)
    if after:
        await _audit_change(session, now, user, before, after, reason)
    return bool(after)


async def governing(session: AsyncSession, user_id: uuid.UUID) -> Subscription | None:
    """The subscription that decides the user's plan: the latest live one, else the latest."""
    rows = (await session.scalars(select(Subscription).where(Subscription.user_id == user_id)
                                  .order_by(Subscription.updated_at.desc()))).all()
    return next((r for r in rows if r.status in LIVE), rows[0] if rows else None)


async def apply_state(ctx: AppContext, session: AsyncSession, user: User, reason: str) -> bool:
    """Write the user's facts from the governing subscription (comped users never change)."""
    if user.subscription_status == "comped":
        return False
    sub = await governing(session, user.id)
    if sub is None:
        return False
    status = STATUS_MAP.get(sub.status)
    if status is None:  # incomplete: the first payment has not completed
        return False
    plan = ctx.settings.billing_plans.get(sub.plan_key or "")
    changes: dict[str, Any] = {"subscription_status": status}
    if status == "past_due":
        if user.past_due_since is None:
            changes["past_due_since"] = sub.updated_at
    elif user.past_due_since is not None:
        changes["past_due_since"] = None
    changes["story_cloud_quota"], changes["device_seat_limit"] = effective_limits(ctx.settings, user, plan, status)
    return await _set(session, ctx.clock.now(), user, changes, reason)


async def _user_for(session: AsyncSession, obj: dict[str, Any]) -> User | None:
    meta = obj.get("metadata") or {}
    for candidate in (meta.get("cbg_user_id"), obj.get("client_reference_id")):
        try:
            if candidate and (u := await session.get(User, uuid.UUID(str(candidate)), with_for_update=True)):
                return u
        except ValueError:
            pass
    customer = obj.get("customer") if isinstance(obj.get("customer"), str) else (obj.get("id") if
                                                                                    obj.get("object") == "customer" else None)
    if customer:
        link = await session.scalar(select(BillingCustomer).where(BillingCustomer.stripe_customer_id == customer))
        if link:
            return await session.get(User, link.user_id, with_for_update=True)
    return None


async def _link_customer(session: AsyncSession, user: User, customer: str | None) -> None:
    if customer:
        await session.execute(pg_insert(BillingCustomer).values(user_id=user.id, stripe_customer_id=customer)
                              .on_conflict_do_nothing())


async def _upsert_sub(ctx: AppContext, session: AsyncSession, user: User, sub: dict[str, Any],
                      created: datetime) -> bool:
    """Store the subscription's state unless the event is older than the last applied one."""
    row = await session.get(Subscription, sub["id"], with_for_update=True)
    if row is not None and created < row.last_event_created:
        return False
    plan = plan_for_price(ctx.settings, _price_of(sub))
    values = dict(user_id=user.id, plan_key=plan.key if plan else (row.plan_key if row else None),
                  status=str(sub.get("status")), current_period_end=_period_end(sub),
                  cancel_at_period_end=bool(sub.get("cancel_at_period_end")), last_event_created=created,
                  updated_at=created)
    if row is None:
        session.add(Subscription(id=sub["id"], **values))
    else:
        for k, v in values.items():
            setattr(row, k, v)
    await session.flush()
    return True


async def handle_event(ctx: AppContext, session: AsyncSession, event: dict[str, Any]) -> str:
    """Process one verified event exactly once. Returns its recorded status (or "replay")."""
    now = ctx.clock.now()
    created = _ts(event.get("created")) or now
    inserted = await session.execute(
        pg_insert(BillingEvent).values(stripe_event_id=str(event["id"]), type=str(event["type"])[:100],
                                       status="failed", created=created, received_at=now)
        .on_conflict_do_nothing().returning(BillingEvent.stripe_event_id)
    )
    if inserted.scalar() is None:
        await session.rollback()
        return "replay"
    row = await session.get(BillingEvent, str(event["id"]))
    assert row is not None
    etype = event["type"]
    obj = ((event.get("data") or {}).get("object")) or {}
    status = "ignored"
    user: User | None = None
    try:
        if etype not in HANDLED:
            status = "ignored"
        elif etype == "customer.deleted":
            user = await _user_for(session, {**obj, "customer": obj.get("id")})
            if user:
                link = await session.get(BillingCustomer, user.id)
                if link:
                    await session.delete(link)
            status = "applied" if user else "unmatched"
        else:
            user = await _user_for(session, obj)
            if user is None:
                status = "unmatched"
            elif etype == "checkout.session.completed":
                await _link_customer(session, user, obj.get("customer"))
                status = "applied"
            elif etype.startswith("customer.subscription."):
                await _link_customer(session, user, obj.get("customer"))
                if not await _upsert_sub(ctx, session, user, obj, created):
                    status = "stale"
                elif user.subscription_status == "comped":
                    status = "skipped_comped"
                else:
                    await apply_state(ctx, session, user, f"Stripe {etype}")
                    status = "applied"
            else:  # invoice.paid / invoice.payment_failed
                sub_id = obj.get("subscription") or (((obj.get("parent") or {}).get("subscription_details") or {})
                                                     .get("subscription"))
                sub = await session.get(Subscription, sub_id, with_for_update=True) if sub_id else None
                if sub is not None and created < sub.last_event_created:
                    status = "stale"
                elif user.subscription_status == "comped":
                    status = "skipped_comped"
                else:
                    if sub is not None:
                        sub.status = "active" if etype == "invoice.paid" else "past_due"
                        sub.last_event_created, sub.updated_at = created, created
                        await session.flush()
                        await apply_state(ctx, session, user, f"Stripe {etype}")
                    status = "applied"
    except Exception:  # noqa: BLE001 - recorded as failed (Stripe retries)
        await session.rollback()
        async with ctx.sessionmaker() as s2:
            await s2.execute(pg_insert(BillingEvent).values(
                stripe_event_id=str(event["id"]), type=str(etype)[:100], status="failed", created=created,
                received_at=now, error_code="exception").on_conflict_do_nothing())
            await s2.commit()
        log.exception("billing event failed", extra={"cbg": {"event": str(event["id"]), "type": etype}})
        raise
    row.status, row.processed_at, row.user_id = status, now, user.id if user else None
    await session.commit()
    log.info("billing event", extra={"cbg": {"event": str(event["id"]), "type": etype, "status": status}})
    return status


# ------------------------------------------------------------- customer side ---


def _require_enabled(ctx: AppContext) -> None:
    if not ctx.settings.cbg_billing_enabled:
        raise ApiError(503, "billing_unavailable", "Billing isn't available right now. Please try again later.")


async def checkout(ctx: AppContext, session: AsyncSession, user: User, plan_key: str) -> str:
    _require_enabled(ctx)
    plan = ctx.settings.billing_plans.get(plan_key)
    if plan is None:
        raise ApiError(400, "unknown_plan", "That plan doesn't exist.")
    if user.subscription_status == "comped":
        raise ApiError(409, "billing_not_needed", "Your account is complimentary — there's nothing to pay.")
    if user.email_verified_at is None:
        raise ApiError(403, "email_not_verified", "Confirm your email address before choosing a plan.")
    current = await governing(session, user.id)
    if current is not None and current.status in LIVE:
        raise ApiError(409, "already_subscribed", "You already have a plan. Use “Manage billing” to change it.")
    hub = ctx.settings.cbg_hub_public_url.rstrip("/")
    try:
        link = await session.get(BillingCustomer, user.id)
        customer = link.stripe_customer_id if link else await ctx.billing.create_customer(user.id, user.email)
        if link is None:
            await _link_customer(session, user, customer)
            await session.commit()
        out = await ctx.billing.create_checkout(customer=customer, price=plan.price_id, user_id=user.id,
                                                success_url=f"{hub}/billing?done=1", cancel_url=f"{hub}/billing")
    except BillingUnavailable:
        raise ApiError(503, "billing_unavailable", "Billing isn't available right now. Please try again later.") from None
    return str(out["url"])


async def portal(ctx: AppContext, session: AsyncSession, user: User) -> str:
    _require_enabled(ctx)
    link = await session.get(BillingCustomer, user.id)
    if link is None:
        raise ApiError(409, "no_billing_account", "Choose a plan first.")
    try:
        out = await ctx.billing.create_portal(customer=link.stripe_customer_id,
                                              return_url=f"{ctx.settings.cbg_hub_public_url.rstrip('/')}/billing")
    except BillingUnavailable:
        raise ApiError(503, "billing_unavailable", "Billing isn't available right now. Please try again later.") from None
    return str(out["url"])


def plans(settings: Settings) -> list[dict[str, Any]]:
    return [{"key": p.key, "label": p.label, "story_cloud_quota": p.story_cloud_quota,
             "device_seat_limit": p.device_seat_limit} for p in settings.billing_plans.values()]


async def subscription_view(ctx: AppContext, session: AsyncSession, user: User) -> dict[str, Any]:
    sub = await governing(session, user.id)
    plan = ctx.settings.billing_plans.get(sub.plan_key or "") if sub else None
    return {
        "enabled": ctx.settings.cbg_billing_enabled,
        "managed_by": "staff" if user.subscription_status == "comped" else "billing",
        "subscription_status": user.subscription_status,
        "plan_key": plan.key if plan else None,
        "plan_label": plan.label if plan else None,
        "stripe_status": sub.status if sub else None,
        "current_period_end": sub.current_period_end if sub else None,
        "cancel_at_period_end": bool(sub.cancel_at_period_end) if sub else False,
        "has_billing_account": await session.get(BillingCustomer, user.id) is not None,
        "plans": plans(ctx.settings),
    }


# ------------------------------------------------------------------ reconcile ---


async def reconcile(ctx: AppContext) -> dict[str, int]:
    """Nightly: compare every billing customer's subscriptions with Stripe and apply drift
    (D5-4). Uses "now" as the event time, so it never undoes a newer webhook."""
    counts = {"customers": 0, "updated": 0, "errors": 0}
    async with ctx.sessionmaker() as session:
        links = (await session.scalars(select(BillingCustomer))).all()
    for link in links:
        counts["customers"] += 1
        try:
            subs = await ctx.billing.list_subscriptions(link.stripe_customer_id)
        except BillingUnavailable:
            counts["errors"] += 1
            continue
        async with ctx.sessionmaker() as session:
            user = await session.get(User, link.user_id, with_for_update=True)
            if user is None:
                continue
            now = ctx.clock.now()
            for sub in subs:
                await _upsert_sub(ctx, session, user, sub, now)
            if await apply_state(ctx, session, user, "Stripe reconcile"):
                counts["updated"] += 1
            await session.commit()
    log.info("billing reconcile", extra={"cbg": counts})
    return counts


async def resync(ctx: AppContext, session: AsyncSession, actor: Actor, user: User, reason: str) -> None:
    """Staff: make a comped user billing-managed again and apply the governing subscription."""
    now = ctx.clock.now()
    sub = await governing(session, user.id)
    status = STATUS_MAP.get(sub.status, "canceled") if sub else "canceled"
    if user.subscription_status == "comped":
        before = {"subscription_status": "comped"}
        user.subscription_status = status
        await _audit_change(session, now, user, before, {"subscription_status": status}, reason, actor)
    await apply_state(ctx, session, user, reason)
    if sub is None:
        await _set(session, now, user, dict(zip(("story_cloud_quota", "device_seat_limit"),
                                                effective_limits(ctx.settings, user, None, status), strict=True)),
                   reason)
