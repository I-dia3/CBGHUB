"""Staff admin API (/admin/v1/*). Served only on the admin host."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select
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
)
from app.api.v1.routes import device_out, ent_out, user_out
from app.context import AppContext
from app.db.models import AdminAuditLog, CreatorStamp, LicensedDevice, StaffUser, User
from app.domain.entitlement import evaluate
from app.domain.rules import CAPABILITIES, ENTITLEMENT_FIELDS, allowed_status_actions, can
from app.errors import ApiError
from app.services import admin, audit, staff_auth
from app.services.admin import AuditFilter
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

