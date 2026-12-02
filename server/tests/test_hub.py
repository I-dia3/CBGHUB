"""Phase 05 Creators' Hub (spec §2, §7, §9.1): public app catalogue, registry edits,
device self-service unlink (password, 2 per 30 days, audited), admin billing views."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import text

from tests.conftest import API, make_client
from tests.helpers import Desktop, csrf, make_staff, staff_login, verified_user

REASON = "pytest hub staff reason"
PASSWORD = "correct horse battery"


async def test_public_app_catalogue(app, owner_engine):
    async with owner_engine.begin() as c:
        await c.execute(text(
            "INSERT INTO app_registry (app_id, display_name, allowed_redirect_uris, availability, sort_order, tagline)"
            " VALUES ('test-maps', 'Maps', '{}', 'coming_soon', 2, 'World maps'),"
            " ('test-hidden', 'Hidden', '{}', 'hidden', 3, '')"))
    async with make_client(app, API, None) as anon:
        r = await anon.get("/api/v1/apps")
    assert r.status_code == 200 and "max-age" in r.headers["cache-control"]
    apps = r.json()["apps"]
    assert [a["app_id"] for a in apps] == ["branch", "test-maps"]
    assert apps[0]["available"] is True and apps[0]["launch_url"] == "https://branch.createbegreat.com"
    assert apps[1] == {"app_id": "test-maps", "name": "Maps", "tagline": "World maps", "icon": None,
                       "availability": "coming_soon", "launch_url": None, "available": False}


async def test_app_registry_edit_is_super_admin_and_audited(admin_client, ctx, owner_engine):
    await staff_login(admin_client, ctx, await make_staff(ctx, "support"))
    r = await admin_client.patch("/admin/v1/apps/branch", json={"reason": REASON, "tagline": "New"},
                                 headers=csrf(admin_client))
    assert r.status_code == 403
    await staff_login(admin_client, ctx, await make_staff(ctx, "super_admin"))
    r = await admin_client.patch("/admin/v1/apps/branch", json={"reason": REASON, "tagline": "Write the series.",
                                                                 "sort_order": 5}, headers=csrf(admin_client))
    assert r.status_code == 200 and r.json()["tagline"] == "Write the series." and r.json()["sort_order"] == 5
    async with owner_engine.connect() as c:
        row = (await c.execute(text("SELECT action, category FROM admin_audit_logs WHERE action = 'app.update'"))).one()
    assert tuple(row) == ("app.update", "system")


async def test_device_unlink(client, desktop_http, ctx, owner_engine, clock, app):
    body = await verified_user(client, ctx)
    desktops = [Desktop() for _ in range(2)]
    for d in desktops:
        assert (await d.link(client, desktop_http)).status_code == 200
    devices = (await client.get("/api/v1/me")).json()["devices"]
    ids = [x["id"] for x in devices]
    r = await client.post(f"/api/v1/me/devices/{ids[0]}/unlink", json={"password": PASSWORD})
    assert r.status_code == 403  # CSRF required
    r = await client.post(f"/api/v1/me/devices/{ids[0]}/unlink", json={"password": "wrong password!"},
                          headers=csrf(client))
    assert r.status_code == 403 and r.json()["code"] == "invalid_password"
    r = await client.post(f"/api/v1/me/devices/{ids[0]}/unlink", json={"password": PASSWORD}, headers=csrf(client))
    assert r.status_code == 200 and r.json()["status"] == "revoked" and r.json()["unlinks_left"] == 1
    # The unlinked machine's next refresh gets the signed denial.
    refreshed = [await d.refresh(desktop_http) for d in desktops]
    assert sorted(r.status_code for r in refreshed) == [200, 403]
    assert next(r for r in refreshed if r.status_code == 403).json()["code"] == "device_revoked"
    # The seat is free: a replacement can link.
    assert (await Desktop().link(client, desktop_http)).status_code == 200
    async with owner_engine.connect() as c:
        actor = (await c.execute(text("SELECT actor_email FROM admin_audit_logs WHERE action = 'device.unlink'"))).scalar()
    assert actor == f"customer:{body['user']['id']}"
    # Staff revokes don't count; owner unlinks are limited to 2 per 30 days.
    devices = [x for x in (await client.get("/api/v1/me")).json()["devices"] if x["status"] == "active"]
    r = await client.post(f"/api/v1/me/devices/{devices[0]['id']}/unlink", json={"password": PASSWORD},
                          headers=csrf(client))
    assert r.status_code == 200 and r.json()["unlinks_left"] == 0
    assert (await Desktop().link(client, desktop_http)).status_code == 200
    devices = [x for x in (await client.get("/api/v1/me")).json()["devices"] if x["status"] == "active"]
    r = await client.post(f"/api/v1/me/devices/{devices[0]['id']}/unlink", json={"password": PASSWORD},
                          headers=csrf(client))
    assert r.status_code == 429 and r.json()["code"] == "unlink_limit" and r.json()["retry_after"] > 0
    clock.advance(timedelta(days=31))
    r = await client.post("/api/v1/auth/login", json={"email": body["user"]["email"], "password": PASSWORD})
    assert r.status_code == 200, r.text  # 31 days later: a fresh sign-in
    r = await client.post(f"/api/v1/me/devices/{devices[0]['id']}/unlink", json={"password": PASSWORD},
                          headers=csrf(client))
    assert r.status_code == 200
    # Another user's device is not found.
    async with make_client(app, API, "https://cbg.localhost") as other:
        await verified_user(other, ctx)
        r = await other.post(f"/api/v1/me/devices/{devices[1]['id']}/unlink", json={"password": PASSWORD},
                             headers=csrf(other))
    assert r.status_code == 404


async def test_admin_billing_views_by_role(admin_client, client, ctx):
    who = (await verified_user(client, ctx))["user"]["id"]
    await staff_login(admin_client, ctx, await make_staff(ctx, "support"))
    detail = (await admin_client.get(f"/admin/v1/users/{who}")).json()
    assert detail["billing"]["can_manage"] is False and detail["billing"]["managed_by"] == "billing"
    r = await admin_client.post(f"/admin/v1/users/{who}/billing/resync",
                                json={"reason": REASON, "expected_version": detail["version"]}, headers=csrf(admin_client))
    assert r.status_code == 403
    assert (await admin_client.get("/admin/v1/billing/unmatched")).status_code == 403
    await staff_login(admin_client, ctx, await make_staff(ctx, "billing"))
    detail = (await admin_client.get(f"/admin/v1/users/{who}")).json()
    assert detail["billing"]["can_manage"] is True
    # Comp, then switch back to billing-managed: no subscription → canceled.
    r = await admin_client.patch(f"/admin/v1/users/{who}/entitlements", json={
        "reason": REASON, "expected_version": detail["version"], "subscription_status": "comped"},
        headers=csrf(admin_client))
    assert r.status_code == 200, r.text
    v = r.json()["user"]["version"]
    r = await admin_client.post(f"/admin/v1/users/{who}/billing/resync", json={"reason": REASON, "expected_version": v},
                                headers=csrf(admin_client))
    assert r.status_code == 200 and r.json()["user"]["user"]["subscription_status"] == "canceled"
    await staff_login(admin_client, ctx, await make_staff(ctx, "super_admin"))
    assert (await admin_client.get("/admin/v1/billing/unmatched")).json() == {"items": []}


def test_landing_page_plans_match_billing_config():
    """web/site/plans.json (rendered at build time) must match the API's plan limits."""
    import json

    from app.config import Settings
    from tests.conftest import REPO_DIR

    site = json.loads((REPO_DIR / "web" / "site" / "plans.json").read_text(encoding="utf-8"))
    api = Settings(_env_file=None).billing_plans
    assert [(p["key"], p["label"], p["story_cloud_quota"], p["device_seat_limit"]) for p in site] == [
        (p.key, p.label, p.story_cloud_quota, p.device_seat_limit) for p in api.values()]
