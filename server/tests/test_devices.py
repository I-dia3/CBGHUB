"""Device licensing end-to-end in-process: PKCE device-link with a fake
desktop client using the REAL branch_core, atomic seats (incl. concurrency),
refresh + rotation, and the denial matrix with signed notices."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import branch_core
import pytest
from sqlalchemy import select, text

from app.db.models import LicensedDevice
from app.services import admin
from app.services.audit import Actor, RequestMeta
from tests.helpers import Desktop, csrf, get_user, register, verified_user

STAFF = Actor(None, "cli:pytest", "super_admin")
REASON = "pytest staff action reason"


async def staff_status(ctx, user_id: str, action: str) -> None:  # noqa: ANN001
    u = await get_user(ctx, user_id)
    async with ctx.sessionmaker() as s:
        await admin.change_status(
            ctx, s, STAFF, user_id=u.id, action=action, reason=REASON, expected_version=u.version, meta=RequestMeta()
        )


async def staff_entitlements(ctx, user_id: str, **changes) -> None:  # noqa: ANN001, ANN003
    u = await get_user(ctx, user_id)
    async with ctx.sessionmaker() as s:
        await admin.update_entitlements(
            ctx, s, STAFF, user_id=u.id, changes=changes, reason=REASON, expected_version=u.version, meta=RequestMeta()
        )


async def device_row(ctx, user_id: str, d: Desktop) -> LicensedDevice:  # noqa: ANN001
    async with ctx.sessionmaker() as s:
        row = await s.scalar(
            select(LicensedDevice).where(
                LicensedDevice.user_id == uuid.UUID(user_id), LicensedDevice.device_id_hash == d.device_id_hash
            )
        )
        assert row is not None
        return row


async def revoke(ctx, user_id: str, d: Desktop) -> None:  # noqa: ANN001
    row = await device_row(ctx, user_id, d)
    u = await get_user(ctx, user_id)
    async with ctx.sessionmaker() as s:
        await admin.revoke_device(
            ctx, s, STAFF, user_id=u.id, device_id=row.id, reason=REASON, expected_version=u.version, meta=RequestMeta()
        )


# ------------------------------------------------------------------ PKCE ----


async def test_pkce_success_lease_verifies_with_published_key(client, desktop_http, ctx, clock):
    body = await verified_user(client, ctx)
    d = Desktop()
    r = await d.link(client, desktop_http)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["lease_key_id"] == "test-2027-01" == branch_core.lease_key_id(out["lease"])
    assert out["entitlement"]["entitled"] is True

    keys = (await desktop_http.get("/.well-known/cbg-license-keys.json")).json()["keys"]
    pk = next(k for k in keys if k["kid"] == out["lease_key_id"])
    import base64

    public_key = base64.urlsafe_b64decode(pk["public_key"] + "=")
    v = branch_core.verify_device_license_lease(out["lease"], d.device_id_hash, public_key, clock.now(), expected_app_id="branch")
    assert v.status == "valid"
    assert v.claims["user_id"] == body["user"]["id"] and v.claims["subscription_status"] == "trial"
    # Trial: lease clamped to the trial end (14 days) == TTL here; check clamp separately below.
    assert v.claims["lease_expires_at"] == clock.now() + timedelta(days=14)
    # Another machine can't use it; another app can't use it.
    assert Desktop().verify(ctx, out["lease"], clock.now()).status == "device_mismatch"
    assert branch_core.verify_device_license_lease(out["lease"], d.device_id_hash, public_key, clock.now(), expected_app_id="other").status == "device_mismatch"
    me = (await client.get("/api/v1/me")).json()
    assert [x["device_name"] for x in me["devices"]] == ["Ada's laptop"]


async def test_unverified_email_cannot_link(client):
    await register(client)
    r = await Desktop().authorize(client)
    assert r.status_code == 403 and r.json()["code"] == "email_unverified"


async def test_authorize_requires_session_and_csrf(client, ctx, app):
    await verified_user(client, ctx)
    d = Desktop()
    r = await client.post("/api/v1/device/authorize", json=d.authorize_body())  # no CSRF header
    assert r.status_code == 403
    client.cookies.clear()
    r = await client.post("/api/v1/device/authorize", json=d.authorize_body())
    assert r.status_code in (401, 403)


@pytest.mark.parametrize(
    "redirect_uri",
    ["branch://auth-callback/", "branch://auth-callback?x=1", "https://evil.example/cb", "BRANCH://auth-callback", "http://127.0.0.1:5000/auth-callback"],
)
async def test_redirect_uri_must_match_exactly(client, ctx, redirect_uri):
    await verified_user(client, ctx)
    r = await Desktop().authorize(client, redirect_uri=redirect_uri)
    assert r.status_code == 400 and r.json()["code"] == "invalid_redirect_uri"


async def test_wrong_verifier_replay_expired_and_wrong_device(client, desktop_http, ctx, clock):
    await verified_user(client, ctx)
    d = Desktop()

    code = d.code_from(await d.authorize(client))
    bad = await desktop_http.post(
        "/api/v1/device/activate", json={"code": code, "code_verifier": "x" * 43, "device_id_hash": d.device_id_hash}
    )
    assert bad.status_code == 400 and bad.json()["code"] == "invalid_grant"
    # The code is burnt even though the attempt failed.
    assert (await d.activate(desktop_http, code)).status_code == 400

    code = d.code_from(await d.authorize(client))
    assert (await d.activate(desktop_http, code)).status_code == 200
    assert (await d.activate(desktop_http, code)).status_code == 400  # replay

    code = d.code_from(await d.authorize(client))
    clock.advance(timedelta(seconds=121))
    assert (await d.activate(desktop_http, code)).status_code == 400  # expired (120 s)

    code = d.code_from(await d.authorize(client))
    other = Desktop()
    r = await d.activate(desktop_http, code, device_id_hash=other.device_id_hash)
    assert r.status_code == 400  # hash must match the one bound at authorize


async def test_state_mismatch_detected_by_client(client, ctx):
    await verified_user(client, ctx)
    d = Desktop()
    r = await d.authorize(client)
    d.state = "a-different-state"
    with pytest.raises(AssertionError):
        d.code_from(r)


async def test_hijacked_deep_link_code_is_useless_without_verifier(client, desktop_http, ctx):
    await verified_user(client, ctx)
    d = Desktop()
    code = d.code_from(await d.authorize(client))
    attacker = Desktop(machine_id=d.machine_id)  # same machine id, different verifier
    r = await attacker.activate(desktop_http, code)
    assert r.status_code == 400


# ----------------------------------------------------------------- seats ----


async def test_seat_limit_and_same_machine_reinstall(client, desktop_http, ctx):
    await verified_user(client, ctx)
    a, b, c = Desktop(name="A"), Desktop(name="B"), Desktop(name="C")
    assert (await a.link(client, desktop_http)).status_code == 200
    assert (await b.link(client, desktop_http)).status_code == 200
    pre = await c.authorize(client)  # non-binding pre-check at authorize
    assert pre.status_code == 409 and pre.json()["code"] == "seat_limit_reached"
    assert sorted(x["device_name"] for x in pre.json()["devices"]) == ["A", "B"]
    # Reinstall on machine A (fresh verifier, same machine id) reuses its seat.
    a2 = Desktop(machine_id=a.machine_id, name="A (reinstalled)")
    assert (await a2.link(client, desktop_http)).status_code == 200
    me = (await client.get("/api/v1/me")).json()
    assert len([x for x in me["devices"] if x["status"] == "active"]) == 2


async def test_seat_enforced_at_activate_too(client, desktop_http, ctx):
    await verified_user(client, ctx)
    a, b, c = Desktop(), Desktop(), Desktop()
    await a.link(client, desktop_http)
    code_c = c.code_from(await c.authorize(client))  # passes pre-check (1 of 2 used)
    await b.link(client, desktop_http)  # takes the last seat
    r = await c.activate(desktop_http, code_c)
    assert r.status_code == 409 and r.json()["code"] == "seat_limit_reached"


async def test_concurrent_activations_for_last_seat_exactly_one_wins(client, desktop_http, ctx):
    await verified_user(client, ctx)
    await Desktop().link(client, desktop_http)  # 1 of 2 seats used
    contenders = [Desktop(name=f"racer-{i}") for i in range(6)]
    codes = []
    for d in contenders:  # all pass the non-binding pre-check
        codes.append(d.code_from(await d.authorize(client)))
    results = await asyncio.gather(*(d.activate(desktop_http, code) for d, code in zip(contenders, codes, strict=True)))
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 409, 409, 409, 409, 409], [r.text for r in results]
    me = (await client.get("/api/v1/me")).json()
    assert len([x for x in me["devices"] if x["status"] == "active"]) == 2


async def test_revoked_rows_free_seats_and_cannot_self_reactivate(client, desktop_http, ctx):
    body = await verified_user(client, ctx)
    uid = body["user"]["id"]
    a, b, c = Desktop(), Desktop(), Desktop()
    await a.link(client, desktop_http)
    await b.link(client, desktop_http)
    await revoke(ctx, uid, a)
    # Revoked machine can't re-link itself by signing in again.
    r = await Desktop(machine_id=a.machine_id).authorize(client)
    assert r.status_code == 403 and r.json()["code"] == "device_revoked"
    # ...but its seat is free for a replacement machine.
    assert (await c.link(client, desktop_http)).status_code == 200


async def test_seat_limit_change_by_staff_takes_effect(client, desktop_http, ctx):
    body = await verified_user(client, ctx)
    uid = body["user"]["id"]
    a, b = Desktop(), Desktop()
    await staff_entitlements(ctx, uid, device_seat_limit=1)
    assert (await a.link(client, desktop_http)).status_code == 200
    assert (await b.authorize(client)).status_code == 409
    await staff_entitlements(ctx, uid, device_seat_limit=3)
    assert (await b.link(client, desktop_http)).status_code == 200


# --------------------------------------------------- refresh & rotation ----


async def test_refresh_rotates_token_and_rolls_lease(client, desktop_http, ctx, clock):
    await verified_user(client, ctx)
    await staff_entitlements(ctx, (await client.get("/api/v1/me")).json()["user"]["id"], subscription_status="active")
    d = Desktop()
    await d.link(client, desktop_http)
    t0 = d.device_token
    clock.advance(timedelta(days=1))
    r = await d.refresh(desktop_http)
    assert r.status_code == 200
    assert d.device_token != t0
    assert d.verify(ctx, d.lease, clock.now()).claims["lease_expires_at"] == clock.now() + timedelta(days=14)


async def test_previous_token_grace_then_reuse_rejected(client, desktop_http, ctx, clock):
    await verified_user(client, ctx)
    d = Desktop()
    await d.link(client, desktop_http)
    t1 = d.device_token
    assert (await d.refresh(desktop_http)).status_code == 200
    t2 = d.device_token
    # Lost response: client retries with t1 within 10 min -> accepted, new token issued.
    clock.advance(timedelta(minutes=5))
    r = await d.refresh(desktop_http, token=t1)
    assert r.status_code == 200
    t3 = d.device_token
    assert t3 not in (t1, t2)
    assert (await d.refresh(desktop_http, token=t2)).status_code == 401  # the never-received token is dead
    clock.advance(timedelta(minutes=6))
    r = await d.refresh(desktop_http, token=t1)  # outside the grace window
    assert r.status_code == 401 and r.json()["code"] == "device_token_invalid"
    assert (await d.refresh(desktop_http, token=t3)).status_code == 200


async def test_cloned_install_loses_the_token_race(client, desktop_http, ctx, clock):
    await verified_user(client, ctx)
    original = Desktop()
    await original.link(client, desktop_http)
    clone = Desktop(machine_id="COPIED-ELSEWHERE", device_token=original.device_token)
    r = await clone.refresh(desktop_http)
    assert r.status_code == 401  # different machine hash
    clock.advance(timedelta(minutes=11))
    await original.refresh(desktop_http)
    await original.refresh(desktop_http)
    stale = Desktop(machine_id=original.machine_id, device_token=clone.device_token)
    assert (await stale.refresh(desktop_http)).status_code == 401


async def test_refresh_binding_and_garbage(desktop_http, client, ctx):
    await verified_user(client, ctx)
    d = Desktop()
    await d.link(client, desktop_http)
    r = await desktop_http.post(
        "/api/v1/device/refresh", json={"device_token": d.device_token, "device_id_hash": d.device_id_hash, "app_id": "other"}
    )
    assert r.status_code == 401
    r = await desktop_http.post(
        "/api/v1/device/refresh", json={"device_token": "A" * 43, "device_id_hash": d.device_id_hash, "app_id": "branch"}
    )
    assert r.status_code == 401 and r.json()["code"] == "device_token_invalid"


# -------------------------------------------------------- denial matrix ----


@pytest.mark.parametrize(
    ("setup", "http", "code", "reason", "notice_status"),
    [
        ("pause", 403, "paused", "staff_pause", "account_paused"),
        ("freeze", 403, "frozen", "staff_freeze", "account_paused"),
        ("lockout", 403, "locked_out", "staff_lockout", "account_paused"),
        ("cancel", 403, "paused", "subscription_ended", "account_paused"),
        ("trial_over", 403, "paused", "subscription_ended", "expired"),
        ("past_due_beyond_grace", 403, "paused", "subscription_ended", "expired"),
        ("revoke", 403, "device_revoked", "staff_revoked", "expired"),
    ],
)
async def test_denied_within_one_refresh(client, desktop_http, ctx, clock, setup, http, code, reason, notice_status):
    body = await verified_user(client, ctx)
    uid = body["user"]["id"]
    d = Desktop()
    assert (await d.link(client, desktop_http)).status_code == 200
    assert (await d.refresh(desktop_http)).status_code == 200
    match setup:
        case "pause" | "freeze" | "lockout":
            await staff_status(ctx, uid, setup)
        case "cancel":
            await staff_entitlements(ctx, uid, subscription_status="canceled")
        case "trial_over":
            clock.advance(timedelta(days=14))
        case "past_due_beyond_grace":
            await staff_entitlements(ctx, uid, subscription_status="past_due")
            clock.advance(timedelta(days=7))
        case "revoke":
            await revoke(ctx, uid, d)
    r = await d.refresh(desktop_http)
    assert r.status_code == http, r.text
    out = r.json()
    assert (out["code"], out["reason"]) == (code, reason)
    assert out["message"]
    # The notice is an authentic, signed record that access was withdrawn.
    v = d.verify(ctx, out["notice"], clock.now())
    assert v.status == notice_status
    assert v.claims["issued_at"] == v.claims["lease_expires_at"]
    # The previously-issued lease is still cryptographically valid offline
    # until it expires (honest limit) — the notice supersedes it when stored.
    assert d.verify(ctx, d.lease, clock.now()).status in ("valid", "expired")


async def test_past_due_inside_grace_is_entitled_and_lease_clamped(client, desktop_http, ctx, clock):
    body = await verified_user(client, ctx)
    uid = body["user"]["id"]
    d = Desktop()
    await d.link(client, desktop_http)
    await staff_entitlements(ctx, uid, subscription_status="past_due")
    clock.advance(timedelta(days=2))
    r = await d.refresh(desktop_http)
    assert r.status_code == 200
    v = d.verify(ctx, d.lease, clock.now())
    assert v.status == "valid" and v.claims["subscription_status"] == "past_due"
    # Clamped to past_due_since + 7d (5 days left), not now + 14d.
    assert v.claims["lease_expires_at"] == clock.now() + timedelta(days=5)


async def test_trial_lease_clamped_to_trial_end(client, desktop_http, ctx, clock):
    await verified_user(client, ctx)
    d = Desktop()
    clock.advance(timedelta(days=10))
    assert (await client.post("/api/v1/auth/refresh", headers=csrf(client))).status_code == 200
    await d.link(client, desktop_http)
    assert d.verify(ctx, d.lease, clock.now()).claims["lease_expires_at"] == clock.now() + timedelta(days=4)


async def test_unlock_restores_and_disabled_app_denies(client, desktop_http, ctx, owner_engine):
    body = await verified_user(client, ctx)
    uid = body["user"]["id"]
    d = Desktop()
    await d.link(client, desktop_http)
    await staff_status(ctx, uid, "pause")
    assert (await d.refresh(desktop_http)).status_code == 403
    await staff_status(ctx, uid, "unlock")
    assert (await d.refresh(desktop_http)).status_code == 200
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE app_registry SET status = 'disabled' WHERE app_id = 'branch'"))
    r = await d.refresh(desktop_http)
    assert r.status_code == 403 and r.json()["code"] == "app_disabled"


async def test_activation_denied_for_paused_account_returns_notice(client, desktop_http, ctx, clock):
    body = await verified_user(client, ctx)
    d = Desktop()
    code = d.code_from(await d.authorize(client))
    await staff_status(ctx, body["user"]["id"], "pause")
    r = await d.activate(desktop_http, code)
    assert r.status_code == 403 and r.json()["code"] == "paused"
    assert d.verify(ctx, r.json()["notice"], clock.now()).status == "account_paused"


async def test_me_reflects_entitlement_for_web(client, ctx):
    body = await verified_user(client, ctx)
    await staff_status(ctx, body["user"]["id"], "pause")
    me = (await client.get("/api/v1/me")).json()  # paused: web session allowed, entitlement denied
    assert me["entitlement"]["entitled"] is False and me["entitlement"]["code"] == "paused"
    assert csrf(client)
