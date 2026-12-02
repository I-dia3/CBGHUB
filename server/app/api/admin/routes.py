"""Staff admin API (/admin/v1/*). Served only on the admin host."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin.staff_deps import (
    clear_staff_cookies,
    current_staff,
    require,
    set_staff_cookies,
    staff_csrf,
)
from app.api.deps import get_ctx, get_session, request_meta
from app.api.schemas import (
    AdminActionOut,
    AdminStampOut,
    AdminUserDetail,
    AdminUserList,
    AdminUserSummary,
    AuditEntryOut,
    AuditListOut,
    ChainReportOut,
    DeviceActionIn,
    EntitlementsPatchIn,
    StaffLoginIn,
    StaffOut,
    StatusActionIn,
    VaultSummaryOut,
    AdminStampKeyOut,
    AdminAiOut,
    AiIndexOut,
    AiUsageDayOut,
    AdminBillingEventOut,
    AdminBillingOut,
    AdminSubscriptionOut,
    AppRegistryOut,
    AppRegistryPatchIn,
    BillingActionIn,
    UnmatchedEventsOut,
)
from app.api.v1.routes import device_out, ent_out, user_out
from app.context import AppContext
from app.ai import indexer
from app.ai.rls import as_user
from app.db.models import AppRegistry, BillingCustomer, BillingEvent, AiJob, AiResult, AiUsage, AudioCache, AdminAuditLog, CreatorStamp, LicensedDevice, Project, ProjectRevision, StaffUser, User
from app.domain.entitlement import evaluate
from app.domain.rules import CAPABILITIES, ENTITLEMENT_FIELDS, allowed_status_actions, can
from app.errors import ApiError
from app.api.sync_schemas import StampCompromiseIn, StampRotateIn
from app.services import admin, audit, billing, staff_auth, stamp_keys, sync, vault
from app.services.admin import AuditFilter
from app.services.audit import RequestMeta
from app.services.staff_auth import StaffPrincipal

router = APIRouter(prefix="/admin/v1", tags=["admin"], dependencies=[Depends(staff_csrf)])


def staff_out(s: StaffUser) -> StaffOut:
    return StaffOut(
        id=s.id,
        email=s.email,
        display_name=s.display_name,
        role=s.role,
        capabilities=sorted(c for c in CAPABILITIES if can(s.role, c)),
    )


def audit_out(r: AdminAuditLog) -> AuditEntryOut:
    return AuditEntryOut(
        id=r.id,
        occurred_at=r.occurred_at,
        staff_id=r.staff_id,
        actor_email=r.actor_email,
        actor_role=r.actor_role,
        category=r.category,
        action=r.action,
        target_type=r.target_type,
        target_user_id=r.target_user_id,
        target_device_id=r.target_device_id,
        target_staff_id=r.target_staff_id,
        reason=r.reason,
        before_state=r.before_state,
        after_state=r.after_state,
        ip=r.ip,
        request_id=r.request_id,
        entry_hash=r.entry_hash.hex(),
    )


# ---------------------------------------------------------------- auth ------


@router.post("/auth/login", response_model=StaffOut)
async def staff_login(
    body: StaffLoginIn,
    request: Request,
    response: Response,
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> StaffOut:
    staff, token, csrf = await staff_auth.login(
        ctx, session, email=body.email, password=body.password, totp_code=body.totp_code, meta=request_meta(request)
    )
    set_staff_cookies(response, ctx.settings, token, csrf)
    return staff_out(staff)


@router.post("/auth/logout", status_code=204)
async def staff_logout(
    request: Request,
    principal: StaffPrincipal = Depends(current_staff),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await staff_auth.logout(ctx, session, principal, request_meta(request))
    response = Response(status_code=204)
    clear_staff_cookies(response)
    return response


@router.get("/auth/me", response_model=StaffOut)
async def staff_me(principal: StaffPrincipal = Depends(current_staff)) -> StaffOut:
    return staff_out(principal.staff)


# --------------------------------------------------------------- users ------


@router.get("/users", response_model=AdminUserList)
async def list_users(
    q: str | None = Query(None, max_length=200),
    status: str | None = Query(None, pattern=r"^(active|paused|frozen|locked_out)$"),
    subscription: str | None = Query(None, pattern=r"^(trial|active|past_due|canceled|comped)$"),
    cursor: str | None = Query(None, max_length=200),
    limit: int = Query(25, ge=1, le=100),
    _: StaffPrincipal = Depends(require("users.read")),
    session: AsyncSession = Depends(get_session),
) -> AdminUserList:
    rows, next_cursor = await admin.search_users(
        session, q=q, status=status, subscription=subscription, cursor=cursor, limit=limit
    )
    return AdminUserList(
        items=[
            AdminUserSummary(
                id=u.id,
                email=u.email,
                display_name=u.display_name,
                account_status=u.account_status,
                subscription_status=u.subscription_status,
                creator_stamp_id=stamp_id,
                created_at=u.created_at,
            )
            for u, stamp_id in rows
        ],
        next_cursor=next_cursor,
    )


async def _detail(ctx: AppContext, session: AsyncSession, viewer: StaffPrincipal, user_id: uuid.UUID) -> AdminUserDetail:
    user = await session.get(User, user_id, populate_existing=True)
    if user is None:
        raise ApiError(404, "not_found", "User not found.")
    stamp = await session.scalar(select(CreatorStamp).where(CreatorStamp.user_id == user.id))
    devs = list(
        (
            await session.scalars(
                select(LicensedDevice)
                .where(LicensedDevice.user_id == user.id)
                .order_by(LicensedDevice.activated_at)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    seats: dict[str, int] = {}
    for d in devs:
        if d.status == "active":
            seats[d.app_id] = seats.get(d.app_id, 0) + 1
    recent, _ = await admin.list_audit(session, viewer.actor, AuditFilter(target_user=user.id), cursor=None, limit=20)
    role = viewer.staff.role
    return AdminUserDetail(
        user=user_out(user),
        version=user.version,
        last_login_at=user.last_login_at,
        creator_stamp=AdminStampOut(
            creator_stamp_id=stamp.creator_stamp_id, pen_name=stamp.pen_name, created_at=stamp.created_at
        )
        if stamp
        else None,
        entitlement=ent_out(evaluate(user, None, None, ctx.clock.now(), past_due_grace=ctx.past_due_grace)),
        devices=[device_out(d) for d in devs],
        active_seats=seats,
        allowed_status_actions=allowed_status_actions(role, user.account_status),
        editable_entitlement_fields=sorted(f for f, (roles, _a) in ENTITLEMENT_FIELDS.items() if role in roles),
        can_manage_devices=can(role, "devices.manage"),
        recent_audit=[audit_out(r) for r in recent],
        vault=await _vault_summary(session, user),
        ai=await _ai_summary(ctx, session, user),
        billing=await _billing_summary(session, user, role),
        stamp_keys=await _stamp_keys(session, user.id),
        can_rotate_stamp=can(role, "stamp.rotate"),
        can_mark_compromised=can(role, "stamp.compromise"),
    )


@router.get("/users/{user_id}", response_model=AdminUserDetail)
async def get_user(
    user_id: uuid.UUID,
    principal: StaffPrincipal = Depends(require("users.read")),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminUserDetail:
    return await _detail(ctx, session, principal, user_id)


@router.post("/users/{user_id}/status", response_model=AdminActionOut)
async def change_status(
    user_id: uuid.UUID,
    body: StatusActionIn,
    request: Request,
    principal: StaffPrincipal = Depends(current_staff),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminActionOut:
    _, row = await admin.change_status(
        ctx,
        session,
        principal.actor,
        user_id=user_id,
        action=body.action,
        reason=body.reason,
        expected_version=body.expected_version,
        meta=request_meta(request),
    )
    return AdminActionOut(user=await _detail(ctx, session, principal, user_id), audit=[audit_out(row)])


@router.post("/users/{user_id}/devices/{device_id}/revoke", response_model=AdminActionOut)
async def revoke_device(
    user_id: uuid.UUID,
    device_id: uuid.UUID,
    body: DeviceActionIn,
    request: Request,
    principal: StaffPrincipal = Depends(current_staff),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminActionOut:
    _, row = await admin.revoke_device(
        ctx,
        session,
        principal.actor,
        user_id=user_id,
        device_id=device_id,
        reason=body.reason,
        expected_version=body.expected_version,
        meta=request_meta(request),
    )
    return AdminActionOut(user=await _detail(ctx, session, principal, user_id), audit=[audit_out(row)])


@router.post("/users/{user_id}/devices/{device_id}/reinstate", response_model=AdminActionOut)
async def reinstate_device(
    user_id: uuid.UUID,
    device_id: uuid.UUID,
    body: DeviceActionIn,
    request: Request,
    principal: StaffPrincipal = Depends(current_staff),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminActionOut:
    _, row = await admin.reinstate_device(
        ctx,
        session,
        principal.actor,
        user_id=user_id,
        device_id=device_id,
        reason=body.reason,
        expected_version=body.expected_version,
        meta=request_meta(request),
    )
    return AdminActionOut(user=await _detail(ctx, session, principal, user_id), audit=[audit_out(row)])


@router.patch("/users/{user_id}/entitlements", response_model=AdminActionOut)
async def update_entitlements(
    user_id: uuid.UUID,
    body: EntitlementsPatchIn,
    request: Request,
    principal: StaffPrincipal = Depends(current_staff),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminActionOut:
    changes = body.model_dump(exclude_unset=True, exclude={"reason", "expected_version"})
    _, rows = await admin.update_entitlements(
        ctx,
        session,
        principal.actor,
        user_id=user_id,
        changes=changes,
        reason=body.reason,
        expected_version=body.expected_version,
        meta=request_meta(request),
    )
    return AdminActionOut(user=await _detail(ctx, session, principal, user_id), audit=[audit_out(r) for r in rows])


# --------------------------------------------------------------- audit ------


async def _vault_summary(session: AsyncSession, user: User) -> VaultSummaryOut:
    """Counts and sizes only (D-P15): no titles, paths or content ever reach staff."""
    projects = await sync.list_projects(session, user.id)
    revisions = await session.scalar(
        select(func.count()).select_from(ProjectRevision).join(Project, Project.id == ProjectRevision.project_id)
        .where(Project.user_id == user.id, Project.status == "active")
    )
    return VaultSummaryOut(
        projects=len(projects),
        stories_used=sum(p.story_count for p in projects),
        story_cloud_quota=user.story_cloud_quota,
        bytes_used=await vault.bytes_used(session, user.id),
        revisions=int(revisions or 0),
        last_sync_at=max((p.updated_at for p in projects if p.head_revision > 0), default=None),
    )


async def _ai_summary(ctx: AppContext, session: AsyncSession, user: User) -> AdminAiOut:
    """Counts only (D3-15): daily totals across features, and per-project index state."""
    since = ctx.clock.now().date() - timedelta(days=13)
    rows = (
        await session.execute(
            select(AiUsage.day, func.sum(AiUsage.requests), func.sum(AiUsage.input_tokens),
                   func.sum(AiUsage.output_tokens), func.sum(AiUsage.dropped), func.sum(AiUsage.errors),
                   func.sum(AiUsage.characters), func.sum(AiUsage.cache_hits), func.sum(AiUsage.images))
            .where(AiUsage.user_id == user.id, AiUsage.day >= since)
            .group_by(AiUsage.day).order_by(AiUsage.day.desc())
        )
    ).all()
    index = []
    for p in await sync.list_projects(session, user.id):
        st = await indexer.status(session, p, ctx.embedder.model_id)
        index.append(AiIndexOut(kind=p.kind, ai_index=p.ai_index, state=st.state, sources=st.sources,
                                chunks=st.chunks, lag=max(0, st.head_revision - st.indexed_revision)))
    await as_user(session, user.id)
    jobs = dict((await session.execute(select(AiJob.status, func.count()).where(AiJob.user_id == user.id)
                                       .group_by(AiJob.status))).all())
    results = dict((await session.execute(select(AiResult.status, func.count()).where(AiResult.user_id == user.id)
                                          .group_by(AiResult.status))).all())
    cache = int(await session.scalar(select(func.coalesce(func.sum(AudioCache.byte_size), 0))
                                     .where(AudioCache.user_id == user.id)) or 0)
    return AdminAiOut(
        usage=[AiUsageDayOut(day=d, requests=int(r), input_tokens=int(i), output_tokens=int(o), dropped=int(x),
                             errors=int(e), characters=int(c), cache_hits=int(h), images=int(g))
               for d, r, i, o, x, e, c, h, g in rows],
        index=index,
        background_jobs={k: int(v) for k, v in jobs.items()},
        background_results={k: int(v) for k, v in results.items()},
        speech_cache_bytes=cache,
    )


async def _billing_summary(session: AsyncSession, user: User, role: str) -> AdminBillingOut:
    """Plan facts and Stripe ids only (no payloads, no card data)."""
    link = await session.get(BillingCustomer, user.id)
    sub = await billing.governing(session, user.id)
    events = (await session.scalars(select(BillingEvent).where(BillingEvent.user_id == user.id)
                                    .order_by(BillingEvent.received_at.desc()).limit(20))).all()
    return AdminBillingOut(
        managed_by="staff" if user.subscription_status == "comped" else "billing",
        stripe_customer_id=link.stripe_customer_id if link else None,
        subscription=AdminSubscriptionOut(id=sub.id, plan_key=sub.plan_key, status=sub.status,
                                          current_period_end=sub.current_period_end,
                                          cancel_at_period_end=sub.cancel_at_period_end) if sub else None,
        story_cloud_quota_override=user.story_cloud_quota_override,
        device_seat_limit_override=user.device_seat_limit_override,
        events=[AdminBillingEventOut(stripe_event_id=e.stripe_event_id, type=e.type, status=e.status,
                                     created=e.created, processed_at=e.processed_at) for e in events],
        can_manage=can(role, "billing.manage"),
    )


async def _billing_user(session: AsyncSession, user_id: uuid.UUID, expected_version: int) -> User:
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise ApiError(404, "not_found", "User not found.")
    if user.version != expected_version:
        raise ApiError(409, "stale_version", "This account changed since you loaded it. Reload and try again.",
                       version=user.version)
    return user


@router.post("/users/{user_id}/billing/resync", response_model=AdminActionOut)
async def billing_resync(
    user_id: uuid.UUID,
    body: BillingActionIn,
    principal: StaffPrincipal = Depends(require("billing.manage")),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminActionOut:
    """Make a comped account billing-managed again and apply its Stripe subscription (audited)."""
    user = await _billing_user(session, user_id, body.expected_version)
    await billing.resync(ctx, session, principal.actor, user, body.reason)
    await session.commit()
    rows, _c = await admin.list_audit(session, principal.actor, AuditFilter(target_user=user_id), cursor=None, limit=3)
    return AdminActionOut(user=await _detail(ctx, session, principal, user_id), audit=[audit_out(r) for r in rows])


@router.post("/users/{user_id}/billing/clear-overrides", response_model=AdminActionOut)
async def billing_clear_overrides(
    user_id: uuid.UUID,
    body: BillingActionIn,
    principal: StaffPrincipal = Depends(require("billing.manage")),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminActionOut:
    """Drop staff quota/seat overrides so the plan's limits apply again (audited)."""
    user = await _billing_user(session, user_id, body.expected_version)
    now = ctx.clock.now()
    before = {"story_cloud_quota_override": user.story_cloud_quota_override,
              "device_seat_limit_override": user.device_seat_limit_override}
    user.story_cloud_quota_override = user.device_seat_limit_override = None
    sub = await billing.governing(session, user.id)
    plan = ctx.settings.billing_plans.get(sub.plan_key or "") if sub else None
    user.story_cloud_quota, user.device_seat_limit = billing.effective_limits(
        ctx.settings, user, plan, user.subscription_status)
    user.version += 1
    user.updated_at = now
    await audit.append(session, now=now, actor=principal.actor, category="entitlement", action="billing.overrides_clear",
                       reason=body.reason, meta=RequestMeta(), target_type="user", target_user_id=user.id, before=before,
                       after={"story_cloud_quota": user.story_cloud_quota, "device_seat_limit": user.device_seat_limit,
                              "version": user.version})
    await session.commit()
    rows, _c = await admin.list_audit(session, principal.actor, AuditFilter(target_user=user_id), cursor=None, limit=1)
    return AdminActionOut(user=await _detail(ctx, session, principal, user_id), audit=[audit_out(r) for r in rows])


@router.get("/billing/unmatched", response_model=UnmatchedEventsOut)
async def billing_unmatched(
    _: StaffPrincipal = Depends(require("billing.unmatched")), session: AsyncSession = Depends(get_session),
) -> UnmatchedEventsOut:
    """Stripe events that matched no account (reconciliation)."""
    rows = (await session.scalars(select(BillingEvent).where(BillingEvent.status.in_(("unmatched", "failed")))
                                  .order_by(BillingEvent.received_at.desc()).limit(100))).all()
    return UnmatchedEventsOut(items=[AdminBillingEventOut(stripe_event_id=e.stripe_event_id, type=e.type, status=e.status,
                                                          created=e.created, processed_at=e.processed_at) for e in rows])


@router.patch("/apps/{app_id}", response_model=AppRegistryOut)
async def patch_app(
    app_id: str,
    body: AppRegistryPatchIn,
    principal: StaffPrincipal = Depends(require("apps.manage")),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AppRegistryOut:
    """Edit the Hub catalogue entry (tagline, availability, order, launch URL), audited."""
    app = await session.get(AppRegistry, app_id, with_for_update=True)
    if app is None:
        raise ApiError(404, "not_found", "App not found.")
    before, after = {}, {}
    for f in ("tagline", "availability", "sort_order", "launch_url"):
        v = getattr(body, f)
        if v is not None and getattr(app, f) != v:
            before[f], after[f] = getattr(app, f), v
            setattr(app, f, v)
    if not after:
        raise ApiError(400, "no_changes", "Nothing to change.")
    await audit.append(session, now=ctx.clock.now(), actor=principal.actor, category="system", action="app.update",
                       reason=body.reason, meta=RequestMeta(), target_type="app", before=before, after=after)
    await session.commit()
    return AppRegistryOut(app_id=app.app_id, display_name=app.display_name, status=app.status, tagline=app.tagline,
                          availability=app.availability, sort_order=app.sort_order, launch_url=app.launch_url)


async def _stamp_keys(session: AsyncSession, user_id: uuid.UUID) -> list[AdminStampKeyOut]:
    stamp = await session.scalar(select(CreatorStamp).where(CreatorStamp.user_id == user_id))
    if stamp is None:
        return []
    return [
        AdminStampKeyOut(
            key_number=k.key_number,
            status=k.status,
            valid_from=k.valid_from,
            retired_at=k.retired_at,
            compromised_at=k.compromised_at,
            public_key_fingerprint=hashlib.sha256(bytes(k.public_key)).hexdigest()[:16],
        )
        for k in await stamp_keys.keys_for(session, stamp)
    ]


async def _stamp_action(
    ctx: AppContext, session: AsyncSession, principal: StaffPrincipal, user_id: uuid.UUID, expected_version: int
) -> tuple[User, CreatorStamp]:
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        raise ApiError(404, "not_found", "User not found.")
    if user.version != expected_version:
        raise ApiError(409, "version_conflict", "This account was changed by someone else. Reload and try again.",
                       current_version=user.version)
    stamp = await stamp_keys.stamp_for_user(session, user.id, lock=True)
    user.version += 1
    user.updated_at = ctx.clock.now()
    return user, stamp


@router.post("/users/{user_id}/stamp/rotate", response_model=AdminActionOut)
async def rotate_stamp(
    user_id: uuid.UUID,
    body: StampRotateIn,
    request: Request,
    principal: StaffPrincipal = Depends(require("stamp.rotate")),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminActionOut:
    user, stamp = await _stamp_action(ctx, session, principal, user_id, body.expected_version)
    await stamp_keys.rotate(ctx, session, stamp, actor=principal.actor, reason=body.reason,
                            meta=request_meta(request), target_user=user.id)
    await session.commit()
    rows, _c = await admin.list_audit(session, principal.actor, AuditFilter(target_user=user.id, action="stamp.rotate"),
                                      cursor=None, limit=1)
    return AdminActionOut(user=await _detail(ctx, session, principal, user_id), audit=[audit_out(r) for r in rows])


@router.post("/users/{user_id}/stamp/compromise", response_model=AdminActionOut)
async def compromise_stamp_key(
    user_id: uuid.UUID,
    body: StampCompromiseIn,
    request: Request,
    principal: StaffPrincipal = Depends(require("stamp.compromise")),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AdminActionOut:
    user, stamp = await _stamp_action(ctx, session, principal, user_id, body.expected_version)
    await stamp_keys.mark_compromised(ctx, session, stamp, key_number=body.key_number,
                                      compromised_at=body.compromised_at, actor=principal.actor, reason=body.reason,
                                      meta=request_meta(request), target_user=user.id)
    await session.commit()
    rows, _c = await admin.list_audit(
        session, principal.actor, AuditFilter(target_user=user.id, action="stamp.key_compromise"), cursor=None, limit=1
    )
    return AdminActionOut(user=await _detail(ctx, session, principal, user_id), audit=[audit_out(r) for r in rows])


@router.get("/audit-logs", response_model=AuditListOut)
async def audit_logs(
    actor: str | None = Query(None, max_length=320),
    action: str | None = Query(None, max_length=64),
    category: str | None = Query(None, pattern=r"^(auth|account|device|entitlement|staff|system)$"),
    target_user: uuid.UUID | None = None,
    target_device: uuid.UUID | None = None,
    from_: datetime | None = Query(None, alias="from"),
    to: datetime | None = None,
    cursor: str | None = Query(None, max_length=200),
    limit: int = Query(50, ge=1, le=200),
    principal: StaffPrincipal = Depends(current_staff),
    session: AsyncSession = Depends(get_session),
) -> AuditListOut:
    rows, next_cursor = await admin.list_audit(
        session,
        principal.actor,
        AuditFilter(actor, action, category, target_user, target_device, from_, to),
        cursor=cursor,
        limit=limit,
    )
    return AuditListOut(items=[audit_out(r) for r in rows], next_cursor=next_cursor)


@router.get("/audit-logs/verify-chain", response_model=ChainReportOut)
async def verify_chain(
    _: StaffPrincipal = Depends(require("audit.verify_chain")), ctx: AppContext = Depends(get_ctx)
) -> ChainReportOut:
    async with ctx.sessionmaker() as session:  # dedicated session: verify expunges as it streams
        report = await audit.verify_chain(session)
    return ChainReportOut(
        ok=report.ok,
        checked=report.checked,
        first_broken_id=report.first_broken_id,
        problem=report.problem,
        head_hash=report.head_hash,
    )

