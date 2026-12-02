"""Test-only hooks (spec §7.5). Mounted ONLY when CBG_ENV=test; absent (404)
under dev/prod. Used by the Playwright E2E suites."""

from __future__ import annotations

import base64
import io
import shutil
import uuid
import zipfile
from datetime import datetime, timedelta

import branch_core
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from fastapi.responses import HTMLResponse, RedirectResponse

from app.api.deps import get_ctx
from app.clock import FrozenClock
from app.context import AppContext
from app.errors import ApiError
from app.db.models import User
from app.security import totp
from app.ai import audits, indexer
from app.services import admin, sync, vault
from app.services.audit import Actor
from app.services.mailer import OutboxMailer
from app.services.sync import Pusher
from app.services.vault import LocalFsBlobStore

router = APIRouter(prefix="/__test__", include_in_schema=False)

# Fixed staff credentials for E2E. TOTP secrets are fixed so tests can compute codes.
SEED_STAFF = [
    ("super@cbg.example.com", "Sam Super", "super_admin", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
    ("support@cbg.example.com", "Sue Support", "support", "KRSXG5DSNFXGOIDBNZSCA4DSN5VWK3TB"),
    ("billing@cbg.example.com", "Bill Billing", "billing", "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U"),
]
SEED_STAFF_PASSWORD = "staff-password-123"

TABLES = (
    "billing_events, subscriptions, billing_customers, device_unlinks, "
    "audio_cache, ai_results, ai_jobs, rag_chunks, rag_sources, index_jobs, ai_usage, ai_buckets, "
    "provenance_signatures, blobs, project_records, project_entries, project_revisions, projects, vault_keys, "
    "creator_stamp_keys, staff_sessions, licensed_devices, device_auth_codes, email_tokens, auth_sessions, "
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
            await conn.execute(text("ALTER TABLE provenance_signatures DISABLE TRIGGER USER"))
            await conn.execute(text(f"TRUNCATE {TABLES} CASCADE"))
            await conn.execute(text("ALTER TABLE admin_audit_logs ENABLE TRIGGER USER"))
            await conn.execute(text("ALTER TABLE provenance_signatures ENABLE TRIGGER USER"))
            await conn.execute(text("UPDATE app_registry SET status = 'active', lease_ttl_days = 14, ai_enabled = true"))
            await conn.execute(text("DELETE FROM app_registry WHERE app_id LIKE 'test-%'"))
            await conn.execute(text("UPDATE app_registry SET availability = 'live', sort_order = 1 WHERE app_id = 'branch'"))
    finally:
        await engine.dispose()
    if isinstance(ctx.mailer, OutboxMailer):
        ctx.mailer.outbox.clear()
    if isinstance(ctx.blob_store, LocalFsBlobStore):
        shutil.rmtree(ctx.blob_store.root, ignore_errors=True)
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


class SyncFixtureIn(_M):
    email: str
    file_b64: str
    title: str = "Fixture project"


@router.post("/sync-fixture")
async def sync_fixture(body: SyncFixtureIn, ctx: AppContext = Depends(get_ctx)) -> dict[str, object]:
    """E2E setup: push a .branch file into a user's cloud vault via the real services."""
    data = base64.b64decode(body.file_b64)
    insp = branch_core.inspect_branch(data)
    async with ctx.sessionmaker() as session:
        user = await session.scalar(select(User).where(User.email == body.email.lower()))
        if user is None:
            raise ApiError(404, "not_found", "No such user.")
        pusher = Pusher(user, None)
        project, _ = await sync.create_project(
            ctx, session, pusher, project_key=insp["manifest"]["project_id"], app_id="branch",
            kind=insp["manifest"]["kind"], title=body.title, story_count=insp["story_count"],
        )
        zf = zipfile.ZipFile(io.BytesIO(data))
        for e in insp["entries"]:
            await vault.put_blob(ctx, session, user.id, bytes(e["sha256"]), zf.read(e["path"]))
        result = await sync.commit(
            ctx, session, pusher, project.id, base_revision=project.head_revision,
            idempotency_key=uuid.uuid4(), root_hash=bytes(insp["content_root"]),
            entries=[(e["path"], bytes(e["sha256"]), e["size"]) for e in insp["entries"]], client_saved_at=None,
        )
    return {"project_id": str(project.id), "revision": result.revision}


@router.post("/ai/run-index")
async def run_index(ctx: AppContext = Depends(get_ctx)) -> dict[str, int]:
    """E2E: run due index jobs inline (the E2E stack has no separate worker)."""
    return {"ran": await indexer.run_pending(ctx, ctx.embedder, "e2e")}


@router.post("/ai/run-audits")
async def run_audits(ctx: AppContext = Depends(get_ctx)) -> dict[str, int]:
    """E2E: run due background reviews inline."""
    return {"ran": await audits.run_pending(ctx, "e2e")}


# ------------------------------------------------------------------ Phase 05 --
# Fake Stripe (CBG_BILLING_PROVIDER=fake): Checkout and Portal pages that post
# SIGNED webhooks through the real handler, so the E2E stack exercises the same path.


def _fake(ctx: AppContext):  # noqa: ANN202
    from app.services.stripe_client import FakeStripe

    if not isinstance(ctx.billing, FakeStripe):
        raise ApiError(404, "not_found", "Not found.")
    return ctx.billing


async def _deliver(ctx: AppContext, etype: str, obj: dict) -> str:
    import json as _json

    from app.services import billing as _billing
    from app.services.stripe_client import sign, verify

    ts = int(ctx.clock.now().timestamp())
    raw = _json.dumps({"id": f"evt_fake_{uuid.uuid4().hex}", "type": etype, "created": ts,
                       "data": {"object": obj}}).encode()
    secret = ctx.settings.cbg_stripe_webhook_secret
    event = verify(raw, sign(raw, secret, ts), [secret], ts, 300)
    async with ctx.sessionmaker() as session:
        return await _billing.handle_event(ctx, session, event)


def _page(title: str, action: str, button: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8"><title>{title}</title></head>
<body><h1>{title}</h1><p>Test mode: no card is charged.</p>
<form method="post" action="{action}"><button type="submit">{button}</button></form></body></html>""")


@router.get("/billing/checkout/{sid}", response_class=HTMLResponse)
async def fake_checkout_page(sid: str, ctx: AppContext = Depends(get_ctx)) -> HTMLResponse:
    fake = _fake(ctx)
    if sid not in fake.sessions:
        raise ApiError(404, "not_found", "Unknown session.")
    return _page("Fake Stripe Checkout", f"/__test__/billing/checkout/{sid}/complete", "Pay (test)")


@router.post("/billing/checkout/{sid}/complete")
async def fake_checkout_complete(sid: str, ctx: AppContext = Depends(get_ctx)) -> RedirectResponse:
    fake = _fake(ctx)
    sess = fake.sessions.pop(sid)
    sub_id = f"sub_fake_{uuid.uuid4().hex[:12]}"
    period_end = int((ctx.clock.now() + timedelta(days=30)).timestamp())
    sub = {"id": sub_id, "object": "subscription", "customer": sess["customer"], "status": "active",
           "cancel_at_period_end": False, "current_period_end": period_end,
           "metadata": {"cbg_user_id": sess["user_id"]}, "items": {"data": [{"price": {"id": sess["price"]}}]}}
    fake.subscriptions[sub_id] = sub
    await _deliver(ctx, "checkout.session.completed", {"id": sid, "object": "checkout.session",
                                                       "customer": sess["customer"], "subscription": sub_id,
                                                       "client_reference_id": sess["user_id"],
                                                       "metadata": {"cbg_user_id": sess["user_id"]}})
    await _deliver(ctx, "customer.subscription.created", sub)
    return RedirectResponse(sess["success_url"], status_code=303)


@router.get("/billing/portal/{customer}", response_class=HTMLResponse)
async def fake_portal_page(customer: str, ctx: AppContext = Depends(get_ctx)) -> HTMLResponse:
    _fake(ctx)
    return _page("Fake Stripe Customer Portal", f"/__test__/billing/portal/{customer}/cancel", "Cancel plan (test)")


@router.post("/billing/portal/{customer}/cancel")
async def fake_portal_cancel(customer: str, ctx: AppContext = Depends(get_ctx)) -> RedirectResponse:
    fake = _fake(ctx)
    for sub in fake.subscriptions.values():
        if sub["customer"] == customer and sub["status"] == "active":
            sub["cancel_at_period_end"] = True
            await _deliver(ctx, "customer.subscription.updated", sub)
    return RedirectResponse(f"{ctx.settings.cbg_hub_public_url.rstrip('/')}/billing", status_code=303)
