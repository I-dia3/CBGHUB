"""Test-only hooks (spec §7.5). Mounted ONLY when CBG_ENV=test; absent (404)
under dev/prod. Used by the Playwright E2E suites."""

from __future__ import annotations

from datetime import datetime, timedelta

import branch_core
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.api.deps import get_ctx
from app.clock import FrozenClock
from app.context import AppContext
from app.errors import ApiError
from app.security import totp
from app.services import admin
from app.services.audit import Actor
from app.services.mailer import OutboxMailer

router = APIRouter(prefix="/__test__", include_in_schema=False)

# Fixed staff credentials for E2E. TOTP secrets are fixed so tests can compute codes.
SEED_STAFF = [
    ("super@cbg.example.com", "Sam Super", "super_admin", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
    ("support@cbg.example.com", "Sue Support", "support", "KRSXG5DSNFXGOIDBNZSCA4DSN5VWK3TB"),
    ("billing@cbg.example.com", "Bill Billing", "billing", "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"),
]
SEED_STAFF_PASSWORD = "staff-password-123"

TABLES = (
    "staff_sessions, licensed_devices, device_auth_codes, email_tokens, auth_sessions, "
    "oauth_identities, creator_stamps, admin_audit_logs, staff_users, users"
)


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClockIn(_M):
    set: datetime | None = None
    advance_seconds: int | None = None


class VerifyLeaseIn(_M):
    token: str
    device_id_hash: str
    expected_app_id: str | None = None


def _clock(ctx: AppContext) -> FrozenClock:
    assert isinstance(ctx.clock, FrozenClock)
    return ctx.clock


@router.get("/clock")
async def get_clock(ctx: AppContext = Depends(get_ctx)) -> dict[str, str]:
    return {"now": ctx.clock.now().isoformat()}


@router.post("/clock")
async def set_clock(body: ClockIn, ctx: AppContext = Depends(get_ctx)) -> dict[str, str]:
    c = _clock(ctx)
    if body.set is not None:
        c.set(body.set)
    if body.advance_seconds:
        c.advance(timedelta(seconds=body.advance_seconds))
    return {"now": c.now().isoformat()}


@router.get("/outbox")
async def outbox(to: str | None = None, ctx: AppContext = Depends(get_ctx)) -> list[dict[str, str]]:
    assert isinstance(ctx.mailer, OutboxMailer)
    return [
        {"to": m.to, "subject": m.subject, "kind": m.kind, "token": m.token, "body": m.body}
        for m in ctx.mailer.outbox
        if to is None or m.to == to.lower()
    ]


@router.post("/reset")
async def reset(ctx: AppContext = Depends(get_ctx)) -> dict[str, str]:
    """Wipe data via the OWNER role (cbg_app can't truncate the audit log)."""
    engine = create_async_engine(ctx.settings.migration_database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE admin_audit_logs DISABLE TRIGGER USER"))
            await conn.execute(text(f"TRUNCATE {TABLES} CASCADE"))
            await conn.execute(text("ALTER TABLE admin_audit_logs ENABLE TRIGGER USER"))
            await conn.execute(text("UPDATE app_registry SET status = 'active', lease_ttl_days = 14"))
    finally:
        await engine.dispose()
    if isinstance(ctx.mailer, OutboxMailer):
        ctx.mailer.outbox.clear()
    _clock(ctx).set(datetime.fromisoformat(ctx.settings.cbg_test_clock_start))
    return {"status": "reset"}


@router.post("/seed")
async def seed(ctx: AppContext = Depends(get_ctx)) -> dict[str, object]:
    """Create the three fixed staff accounts (one per role) with fixed TOTP secrets."""
    created = []
    async with ctx.sessionmaker() as session:
        for email, name, role, secret in SEED_STAFF:
            try:
                new = await admin.create_staff(
                    ctx,
                    session,
                    Actor.cli("test-seed"),
                    email=email,
                    display_name=name,
                    password=SEED_STAFF_PASSWORD,
                    role=role,
                    with_totp=True,
                    reason="E2E seed of fixed staff accounts",
                )
            except ApiError as exc:
                if exc.code == "email_taken":
                    continue
                raise
            # Replace the random secret with the fixed one.
            new.staff.totp_secret_enc = totp.encrypt_secret(ctx.settings.staff_totp_key_bytes, new.staff.id, secret)
            session.add(new.staff)
            await session.commit()
            created.append(email)
    return {"created": created, "password": SEED_STAFF_PASSWORD, "totp": {e: s for e, _n, _r, s in SEED_STAFF}}


@router.post("/verify-lease")
async def verify_lease(body: VerifyLeaseIn, ctx: AppContext = Depends(get_ctx)) -> dict[str, object]:
    """Lets the E2E 'desktop harness' verify a lease with the real Rust core."""
    v = branch_core.verify_device_license_lease(
        body.token, body.device_id_hash, ctx.license_public_key, ctx.clock.now(), expected_app_id=body.expected_app_id
    )
    claims = {k: (x.isoformat() if isinstance(x, datetime) else x) for k, x in (v.claims or {}).items()}
    return {"status": v.status, "claims": claims or None}


@router.post("/device-id-hash")
async def device_id_hash(body: dict[str, str]) -> dict[str, str]:
    return {"device_id_hash": branch_core.derive_device_id_hash(body["app_id"], body["machine_id"])}
