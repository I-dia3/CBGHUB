"""Branch Phase 15 P1: ``GET /api/v1/me`` accepts the desktop's device Bearer token as well as the
web's cookie session. The Bearer path is the one sync uses (``device_bearer``): the account binding
is checked first, the device, user and ``session_epoch`` are re-loaded, and the entitlement is
evaluated with the device, so a revoked device shows here as it does on sync. ``PATCH /me`` stays
cookie-only."""

from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
from sqlalchemy import text

from app.services import admin
from app.services.audit import Actor, RequestMeta
from tests.conftest import ADMIN, make_client
from tests.helpers import Desktop, csrf, get_user, make_staff, staff_login, verified_user

HDR = "X-CBG-Expect-User"
STAFF = Actor(None, "cli:pytest", "super_admin")
REASON = "pytest staff action reason"


async def linked(client, desktop_http, ctx):  # noqa: ANN001, ANN201
    uid = (await verified_user(client, ctx))["user"]["id"]
    d = Desktop()
    assert (await d.link(client, desktop_http)).status_code == 200
    return uid, d


def bearer(d: Desktop, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {d.access_token}", **extra}


async def me(http: httpx.AsyncClient, d: Desktop, **extra: str) -> httpx.Response:
    return await http.get("/api/v1/me", headers=bearer(d, **extra))


async def test_bearer_reads_me_with_the_same_shape_as_the_cookie(client, desktop_http, ctx):
    uid, d = await linked(client, desktop_http, ctx)
    web = await client.get("/api/v1/me")
    r = await me(desktop_http, d, **{HDR: uid})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == uid
    assert r.json().keys() == web.json().keys()
    assert r.json()["user"] == web.json()["user"]
    assert r.json()["creator_stamp"] == web.json()["creator_stamp"]
    assert r.json()["entitlement"]["entitled"] is True
    assert [x["id"] for x in r.json()["devices"]] == [x["id"] for x in web.json()["devices"]]
    # No cookies were sent on the desktop client
    assert not desktop_http.cookies


async def test_bearer_for_another_account_is_a_mismatch(client, desktop_http, ctx):
    uid, d = await linked(client, desktop_http, ctx)
    for other in (str(uuid.uuid4()), "not-a-user-id", ""):
        r = await me(desktop_http, d, **{HDR: other})
        assert r.status_code == 409 and r.json()["code"] == "account_mismatch"
    assert (await me(desktop_http, d, **{HDR: uid.upper()})).status_code == 200


async def test_bad_expired_and_foreign_tokens_are_refused(client, desktop_http, ctx, clock):
    _, d = await linked(client, desktop_http, ctx)
    assert (await desktop_http.get("/api/v1/me", headers={"Authorization": "Bearer garbage"})).status_code == 401
    # A customer access JWT is not a device token
    at = client.cookies.get("cbg_at")
    assert (await desktop_http.get("/api/v1/me", headers={"Authorization": f"Bearer {at}"})).status_code == 401
    clock.advance(timedelta(minutes=16))
    assert (await me(desktop_http, d)).status_code == 401
    assert (await d.refresh(desktop_http)).status_code == 200
    assert (await me(desktop_http, d)).status_code == 200


async def test_revoked_device_shows_in_the_entitlement(app, client, desktop_http, ctx):
    uid, d = await linked(client, desktop_http, ctx)
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "support"))
        detail = (await a.get(f"/admin/v1/users/{uid}")).json()
        r = await a.post(
            f"/admin/v1/users/{uid}/devices/{detail['devices'][0]['id']}/revoke",
            json={"reason": REASON, "expected_version": detail["version"]},
            headers=csrf(a),
        )
        assert r.status_code == 200
    r = await me(desktop_http, d)
    assert r.status_code == 200
    assert r.json()["entitlement"]["entitled"] is False
    assert r.json()["entitlement"]["code"] == "device_revoked"
    # The web session has no device: unchanged
    assert (await client.get("/api/v1/me")).json()["entitlement"]["entitled"] is True


async def test_disabled_app_shows_in_the_entitlement(client, desktop_http, ctx, owner_engine):
    _, d = await linked(client, desktop_http, ctx)
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE app_registry SET status='disabled' WHERE app_id='branch'"))
    r = await me(desktop_http, d)
    assert r.status_code == 200
    assert r.json()["entitlement"]["code"] == "app_disabled"


async def test_paused_account_reads_me_as_paused(client, desktop_http, ctx):
    uid, d = await linked(client, desktop_http, ctx)
    u = await get_user(ctx, uid)
    async with ctx.sessionmaker() as s:
        await admin.change_status(ctx, s, STAFF, user_id=u.id, action="pause", reason=REASON,
                                  expected_version=u.version, meta=RequestMeta())
    r = await me(desktop_http, d)
    assert r.status_code == 200
    assert r.json()["entitlement"]["code"] == "paused"


async def test_freeze_bumps_the_epoch_and_the_bearer_stops(client, desktop_http, ctx):
    uid, d = await linked(client, desktop_http, ctx)
    u = await get_user(ctx, uid)
    async with ctx.sessionmaker() as s:
        await admin.change_status(ctx, s, STAFF, user_id=u.id, action="freeze", reason=REASON,
                                  expected_version=u.version, meta=RequestMeta())
    assert (await me(desktop_http, d)).status_code == 401
    refreshed = await d.refresh(desktop_http)
    assert refreshed.status_code == 403 and refreshed.json()["code"] == "frozen"


async def test_cookie_path_is_unchanged_and_patch_stays_cookie_only(client, desktop_http, ctx):
    uid, d = await linked(client, desktop_http, ctx)
    assert (await client.get("/api/v1/me")).status_code == 200
    assert (await desktop_http.get("/api/v1/me")).status_code == 401  # neither cookie nor Bearer
    r = await desktop_http.patch("/api/v1/me", json={"pen_name": "Bearer pen"}, headers=bearer(d))
    assert r.status_code in (401, 403)
    assert (await client.get("/api/v1/me")).json()["creator_stamp"]["pen_name"] != "Bearer pen"
    assert (await client.get("/api/v1/me", headers={HDR: uid})).status_code == 200
