"""Staff realm: isolation from customers (both directions), TOTP login,
sessions, RBAC matrix, field-level entitlement RBAC, optimistic concurrency,
mandatory reasons, session kill-switch, staff-management guards."""

from __future__ import annotations

import uuid
from datetime import timedelta

import jwt
import pytest
from sqlalchemy import select

from app.db.models import AdminAuditLog, StaffUser
from app.security import totp
from app.services import admin
from app.services.audit import Actor, RequestMeta
from tests.conftest import ADMIN, API, make_client
from tests.helpers import Desktop, csrf, get_user, make_staff, register, staff_login, user_version, verified_user

REASON = "Customer requested via ticket #1234"


async def audit_rows(ctx, **where) -> list[AdminAuditLog]:  # noqa: ANN001, ANN003
    async with ctx.sessionmaker() as s:
        stmt = select(AdminAuditLog).order_by(AdminAuditLog.id)
        for k, v in where.items():
            stmt = stmt.where(getattr(AdminAuditLog, k) == v)
        return list((await s.scalars(stmt)).all())


# -------------------------------------------------------------- isolation ---


async def test_customer_cookie_is_sent_to_admin_host_but_ignored(app, ctx):
    async with make_client(app, API, "https://cbg.localhost") as browser:
        await register(browser)
        # Same cookie jar, admin host: the domain-scoped customer cookies ARE sent...
        r = await browser.get(f"{ADMIN}/admin/v1/users", headers={"Origin": ADMIN})
        req_cookies = r.request.headers.get("cookie", "")
        assert "cbg_at=" in req_cookies
        # ...and are ignored.
        assert r.status_code == 401
        assert (await browser.get(f"{ADMIN}/admin/v1/auth/me")).status_code == 401


async def test_staff_cookie_is_host_only_and_ignored_by_customer_api(app, ctx):
    creds = await make_staff(ctx, "super_admin")
    async with make_client(app, ADMIN, ADMIN) as browser:
        r = await staff_login(browser, ctx, creds)
        set_cookie = [c for c in r.headers.get_list("set-cookie") if c.startswith("__Host-cbg_staff=")][0].lower()
        assert "httponly" in set_cookie and "secure" in set_cookie and "samesite=strict" in set_cookie
        assert "path=/" in set_cookie and "domain=" not in set_cookie
        # Host-only: the jar won't send it to api.*; even if forced, the customer API ignores it.
        r = await browser.get(f"{API}/api/v1/me")
        assert "__Host-cbg_staff" not in r.request.headers.get("cookie", "")
        token = next(c.value for c in browser.cookies.jar if c.name == "__Host-cbg_staff")
        r = await browser.get(f"{API}/api/v1/me", headers={"Cookie": f"__Host-cbg_staff={token}; cbg_at={token}"})
        assert r.status_code == 401


async def test_tokens_from_other_realm_secrets_never_validate(app, ctx, clock):
    body = None
    async with make_client(app, API, "https://cbg.localhost") as browser:
        body = await register(browser)
        now = int(clock.now().timestamp())
        claims = {"iss": "cbg-customer", "aud": "cbg-api", "sub": body["user"]["id"], "sid": str(uuid.uuid4()), "epo": 0, "iat": now, "exp": now + 600}
        for wrong_secret in (ctx.settings.cbg_staff_totp_key, ctx.settings.cbg_kek, "x" * 40):
            forged = jwt.encode(claims, wrong_secret, algorithm="HS256")
            r = await browser.get("/api/v1/me", headers={"Cookie": f"cbg_at={forged}"})
            assert r.status_code == 401
        none_alg = jwt.encode(claims, None, algorithm="none")
        assert (await browser.get("/api/v1/me", headers={"Cookie": f"cbg_at={none_alg}"})).status_code == 401
        # A real customer JWT presented as a staff session.
        at = browser.cookies.get("cbg_at")
    async with make_client(app, ADMIN, ADMIN) as admin_browser:
        r = await admin_browser.get("/admin/v1/auth/me", headers={"Cookie": f"__Host-cbg_staff={at}"})
        assert r.status_code == 401


async def test_host_routing_guard(app, ctx):
    creds = await make_staff(ctx, "super_admin")
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, creds)
        assert (await a.get("/admin/v1/auth/me")).status_code == 200
        assert (await a.get(f"{API}/admin/v1/auth/me")).status_code == 404  # admin API not on api host
        assert (await a.get("/api/v1/me")).status_code == 404  # customer API not on admin host


# -------------------------------------------------------------------- login -


async def test_totp_required_and_replay_rejected(admin_client, ctx, clock):
    creds = await make_staff(ctx, "support")
    base = {"email": creds.email, "password": creds.password}
    assert (await admin_client.post("/admin/v1/auth/login", json=base)).status_code == 401
    assert (await admin_client.post("/admin/v1/auth/login", json={**base, "totp_code": "000000"})).status_code == 401
    code = totp.code_at(creds.secret, clock.now())
    assert (await admin_client.post("/admin/v1/auth/login", json={**base, "totp_code": code})).status_code == 200
    assert (await admin_client.post("/admin/v1/auth/login", json={**base, "totp_code": code})).status_code == 401
    failed = await audit_rows(ctx, action="staff.login_failed")
    assert [r.reason for r in failed] == ["bad_totp", "bad_totp", "bad_totp"]
    assert len(await audit_rows(ctx, action="staff.login")) == 1


async def test_failed_logins_audited_incl_unknown_email(admin_client, ctx):
    r = await admin_client.post("/admin/v1/auth/login", json={"email": "ghost@cbg.example.com", "password": "x" * 12})
    assert r.status_code == 401 and r.json()["message"] == "Invalid email, password, or authentication code."
    (row,) = await audit_rows(ctx, action="staff.login_failed")
    assert row.staff_id is None and row.actor_email == "ghost@cbg.example.com" and row.category == "auth"


async def test_staff_login_throttle(admin_client, ctx):
    creds = await make_staff(ctx, "support")
    for _ in range(5):
        await admin_client.post("/admin/v1/auth/login", json={"email": creds.email, "password": "wrong password"})
    r = await admin_client.post("/admin/v1/auth/login", json={"email": creds.email, "password": creds.password})
    assert r.status_code == 429


async def test_mfa_not_enrolled_refused_when_required(admin_client, ctx):
    async with ctx.sessionmaker() as s:
        with pytest.raises(Exception, match="TOTP is mandatory"):
            await admin.create_staff(ctx, s, Actor.cli("t"), email="nomfa@cbg.example.com", display_name="N",
                                     password="password1234", role="support", with_totp=False, reason="no mfa account")


async def test_session_idle_and_absolute_timeouts_and_logout(admin_client, ctx, clock):
    creds = await make_staff(ctx, "support")
    await staff_login(admin_client, ctx, creds)
    assert (await admin_client.get("/admin/v1/auth/me")).status_code == 200
    clock.advance(timedelta(minutes=31))
    assert (await admin_client.get("/admin/v1/auth/me")).status_code == 401  # idle

    await staff_login(admin_client, ctx, creds)
    for _ in range(17):  # stay active, but cross 8h absolute
        clock.advance(timedelta(minutes=29))
        r = await admin_client.get("/admin/v1/auth/me")
    assert r.status_code == 401

    await staff_login(admin_client, ctx, creds)
    assert (await admin_client.post("/admin/v1/auth/logout", headers=csrf(admin_client))).status_code == 204
    assert (await admin_client.get("/admin/v1/auth/me")).status_code == 401


async def test_disabled_staff_kicked_immediately(admin_client, ctx):
    boss = await make_staff(ctx, "super_admin")
    creds = await make_staff(ctx, "support")
    await staff_login(admin_client, ctx, creds)
    async with ctx.sessionmaker() as s:
        await admin.disable_staff(ctx, s, Actor(boss.id, boss.email, "super_admin"), email=creds.email, reason="Left the company today")
    assert (await admin_client.get("/admin/v1/auth/me")).status_code == 401
    r = await admin_client.post(
        "/admin/v1/auth/login", json={"email": creds.email, "password": creds.password, "totp_code": totp.code_at(creds.secret, ctx.clock.now())}
    )
    assert r.status_code == 401


async def test_admin_csrf_and_origin(admin_client, ctx, client):
    creds = await make_staff(ctx, "super_admin")
    await staff_login(admin_client, ctx, creds)
    u = await register(client)
    url = f"/admin/v1/users/{u['user']['id']}/status"
    body = {"action": "pause", "reason": REASON, "expected_version": 1}
    assert (await admin_client.post(url, json=body)).json()["code"] == "csrf_failed"
    r = await admin_client.post(url, json=body, headers={**csrf(admin_client), "Origin": "https://cbg.localhost"})
    assert r.json()["code"] == "bad_origin"
    assert (await admin_client.post(url, json=body, headers=csrf(admin_client))).status_code == 200


async def test_admin_headers(admin_client, ctx):
    creds = await make_staff(ctx, "billing")
    await staff_login(admin_client, ctx, creds)
    r = await admin_client.get("/admin/v1/users")
    assert r.headers["cache-control"] == "no-store" and "noindex" in r.headers["x-robots-tag"]


# ------------------------------------------------------------------- RBAC ---


@pytest.fixture
async def world(app, ctx, client, desktop_http):  # noqa: ANN001, ANN201
    """A verified customer with one active device."""
    body = await verified_user(client, ctx)
    d = Desktop()
    assert (await d.link(client, desktop_http)).status_code == 200
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        detail = (await a.get(f"/admin/v1/users/{body['user']['id']}")).json()
    return {"user_id": body["user"]["id"], "device_id": detail["devices"][0]["id"]}


def _calls(w: dict) -> dict[str, tuple[str, str, dict | None]]:
    u, d = w["user_id"], w["device_id"]
    return {
        "search": ("GET", "/admin/v1/users?q=example", None),
        "detail": ("GET", f"/admin/v1/users/{u}", None),
        "pause": ("POST", f"/admin/v1/users/{u}/status", {"action": "pause"}),
        "freeze": ("POST", f"/admin/v1/users/{u}/status", {"action": "freeze"}),
        "lockout": ("POST", f"/admin/v1/users/{u}/status", {"action": "lockout"}),
        "revoke": ("POST", f"/admin/v1/users/{u}/devices/{d}/revoke", {}),
        "seat_limit": ("PATCH", f"/admin/v1/users/{u}/entitlements", {"device_seat_limit": 5}),
        "subscription": ("PATCH", f"/admin/v1/users/{u}/entitlements", {"subscription_status": "comped"}),
        "quota": ("PATCH", f"/admin/v1/users/{u}/entitlements", {"story_cloud_quota": 10}),
        "audit": ("GET", "/admin/v1/audit-logs", None),
        "verify_chain": ("GET", "/admin/v1/audit-logs/verify-chain", None),
    }


MATRIX = {
    #               search detail pause freeze lockout revoke seat  subs  quota audit verify
    "super_admin": (200, 200, 200, 200, 200, 200, 200, 200, 200, 200, 200),
    "support":     (200, 200, 200, 200, 403, 200, 200, 403, 403, 200, 403),
    "billing":     (200, 200, 403, 403, 403, 403, 403, 200, 200, 200, 403),
}


@pytest.mark.parametrize("role", list(MATRIX))
@pytest.mark.parametrize("call_index", range(11))
async def test_role_endpoint_matrix(app, ctx, world, role, call_index):
    name, (method, url, body) = list(_calls(world).items())[call_index]
    expected = MATRIX[role][call_index]
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, role))
        if body is not None:
            body = {**body, "reason": REASON, "expected_version": await user_version(a, world["user_id"])}
        r = await a.request(method, url, json=body, headers=csrf(a))
        assert r.status_code == expected, (role, name, r.text)
        if expected == 403:
            assert r.json()["code"] == "forbidden"


async def test_field_level_entitlement_rbac(app, ctx, world):
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "support"))
        v = await user_version(a, world["user_id"])
        r = await a.patch(
            f"/admin/v1/users/{world['user_id']}/entitlements",
            json={"device_seat_limit": 3, "story_cloud_quota": 9, "reason": REASON, "expected_version": v},
            headers=csrf(a),
        )
        assert r.status_code == 403 and r.json()["fields"] == ["story_cloud_quota"]
        assert (await get_user(ctx, world["user_id"])).device_seat_limit == 2  # nothing applied


async def test_ui_hints_follow_role(app, ctx, world):
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "billing"))
        d = (await a.get(f"/admin/v1/users/{world['user_id']}")).json()
        assert d["allowed_status_actions"] == [] and d["can_manage_devices"] is False
        assert d["editable_entitlement_fields"] == ["past_due_since", "story_cloud_quota", "subscription_status", "trial_ends_at"]
        assert "password_hash" not in str(d) and "totp" not in str(d) and "encrypted" not in str(d)


# -------------------------------------------------- actions & invariants ---


async def test_optimistic_concurrency(app, ctx, world):
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        v = await user_version(a, world["user_id"])
        url = f"/admin/v1/users/{world['user_id']}/status"
        assert (await a.post(url, json={"action": "pause", "reason": REASON, "expected_version": v}, headers=csrf(a))).status_code == 200
        r = await a.post(url, json={"action": "freeze", "reason": REASON, "expected_version": v}, headers=csrf(a))
        assert r.status_code == 409 and r.json()["code"] == "version_conflict" and r.json()["current_version"] == v + 1


@pytest.mark.parametrize("reason", [None, "", "too short", "         x         "])
async def test_reason_required_no_state_change(app, ctx, world, reason):
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        v = await user_version(a, world["user_id"])
        body = {"action": "freeze", "expected_version": v}
        if reason is not None:
            body["reason"] = reason
        r = await a.post(f"/admin/v1/users/{world['user_id']}/status", json=body, headers=csrf(a))
        assert r.status_code == 422
    assert (await get_user(ctx, world["user_id"])).account_status == "active"
    assert await audit_rows(ctx, category="account") == []


async def test_invalid_transitions(app, ctx, world):
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        url = f"/admin/v1/users/{world['user_id']}/status"
        for action in ("unlock", "reactivate"):
            v = await user_version(a, world["user_id"])
            r = await a.post(url, json={"action": action, "reason": REASON, "expected_version": v}, headers=csrf(a))
            assert r.status_code == 409 and r.json()["code"] == "invalid_transition"


@pytest.mark.parametrize(("action", "kicked"), [("pause", False), ("freeze", True), ("lockout", True)])
async def test_status_change_and_customer_sessions(app, ctx, client, action, kicked):
    body = await register(client)
    uid = body["user"]["id"]
    assert (await client.get("/api/v1/me")).status_code == 200
    before = await get_user(ctx, uid)
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        r = await a.post(
            f"/admin/v1/users/{uid}/status",
            json={"action": action, "reason": REASON, "expected_version": before.version},
            headers=csrf(a),
        )
        assert r.status_code == 200
        out = r.json()
        assert out["user"]["user"]["account_status"] == {"pause": "paused", "freeze": "frozen", "lockout": "locked_out"}[action]
        assert out["audit"][0]["reason"] == REASON
    after = await get_user(ctx, uid)
    assert after.version == before.version + 1
    assert (after.session_epoch == before.session_epoch + 1) is kicked
    # Web access ends on the very next request (no waiting for JWT expiry).
    assert ((await client.get("/api/v1/me")).status_code == 401) is kicked
    assert ((await client.post("/api/v1/auth/refresh", headers=csrf(client))).status_code == 401) is kicked


async def test_frozen_user_can_sign_in_to_see_status_locked_out_cannot(app, ctx, client):
    body = await register(client, email="f@example.com")
    uid = body["user"]["id"]
    async with ctx.sessionmaker() as s:
        u = await get_user(ctx, uid)
        await admin.change_status(ctx, s, Actor(None, "cli:t", "super_admin"), user_id=u.id, action="freeze",
                                  reason=REASON, expected_version=u.version, meta=RequestMeta())
    r = await client.post("/api/v1/auth/login", json={"email": "f@example.com", "password": "correct horse battery"})
    assert r.status_code == 200 and r.json()["entitlement"]["code"] == "frozen"
    async with ctx.sessionmaker() as s:
        u = await get_user(ctx, uid)
        await admin.change_status(ctx, s, Actor(None, "cli:t", "super_admin"), user_id=u.id, action="lockout",
                                  reason=REASON, expected_version=u.version, meta=RequestMeta())
    r = await client.post("/api/v1/auth/login", json={"email": "f@example.com", "password": "correct horse battery"})
    assert r.status_code == 403 and r.json()["code"] == "locked_out"


async def test_revoke_frees_seat_and_reinstate_respects_limit(app, ctx, client, desktop_http, world):
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "support"))
        uid, did = world["user_id"], world["device_id"]
        v = await user_version(a, uid)
        r = await a.post(f"/admin/v1/users/{uid}/devices/{did}/revoke", json={"reason": REASON, "expected_version": v}, headers=csrf(a))
        assert r.status_code == 200 and r.json()["user"]["active_seats"] == {}
        assert (await Desktop().link(client, desktop_http)).status_code == 200  # replacement
        assert (await Desktop().link(client, desktop_http)).status_code == 200  # 2/2
        v = await user_version(a, uid)
        r = await a.post(f"/admin/v1/users/{uid}/devices/{did}/reinstate", json={"reason": REASON, "expected_version": v}, headers=csrf(a))
        assert r.status_code == 409 and r.json()["code"] == "seat_limit_reached"


async def test_search_by_email_stamp_device(app, ctx, client, world):
    me = (await client.get("/api/v1/me")).json()
    stamp = me["creator_stamp"]["creator_stamp_id"]
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "billing"))
        for q in (me["user"]["email"][:8], stamp, stamp[:9], "Ada's lap", me["user"]["id"]):
            items = (await a.get("/admin/v1/users", params={"q": q})).json()["items"]
            assert [i["id"] for i in items] == [me["user"]["id"]], q
        assert (await a.get("/admin/v1/users", params={"q": "nomatch-xyz"})).json()["items"] == []
        assert (await a.get("/admin/v1/users", params={"status": "frozen"})).json()["items"] == []


async def test_user_pagination(app, ctx, client, clock):
    for _ in range(5):
        await register(client)
        clock.advance(timedelta(seconds=1))
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "support"))
        seen, cursor = [], None
        while True:
            page = (await a.get("/admin/v1/users", params={"limit": 2, **({"cursor": cursor} if cursor else {})})).json()
            seen += [i["id"] for i in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert len(seen) == len(set(seen)) == 5


# ------------------------------------------------- staff management (CLI) ---


async def test_no_staff_management_over_http(admin_client, ctx):
    await staff_login(admin_client, ctx, await make_staff(ctx, "super_admin"))
    for method, url in (("POST", "/admin/v1/staff"), ("PATCH", "/admin/v1/staff/me"), ("POST", "/admin/v1/auth/register")):
        r = await admin_client.request(method, url, json={}, headers=csrf(admin_client))
        assert r.status_code in (404, 405)


async def test_self_and_last_super_admin_guards(ctx):
    boss = await make_staff(ctx, "super_admin")
    actor = Actor(boss.id, boss.email, "super_admin")
    async with ctx.sessionmaker() as s:
        with pytest.raises(Exception, match="themselves"):
            await admin.disable_staff(ctx, s, actor, email=boss.email, reason="trying to disable myself")
    async with ctx.sessionmaker() as s:
        with pytest.raises(Exception, match="own role"):
            await admin.change_staff_role(ctx, s, actor, email=boss.email, role="support", reason="self demotion attempt")
    async with ctx.sessionmaker() as s:
        with pytest.raises(Exception, match="last active super_admin"):
            await admin.disable_staff(ctx, s, Actor.cli("ops"), email=boss.email, reason="removing the only super admin")
    support = await make_staff(ctx, "support")
    async with ctx.sessionmaker() as s:
        with pytest.raises(Exception, match="role does not allow"):
            await admin.change_staff_role(ctx, s, Actor(support.id, support.email, "support"), email=support.email,
                                          role="super_admin", reason="self promotion attempt")
    async with ctx.sessionmaker() as s:
        await admin.change_staff_role(ctx, s, actor, email=support.email, role="billing", reason="moved to billing team")
    async with ctx.sessionmaker() as s:
        assert (await s.scalar(select(StaffUser.role).where(StaffUser.id == support.id))) == "billing"
    assert [r.action for r in await audit_rows(ctx, category="staff")][-1] == "staff.role_change"

