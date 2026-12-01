"""Audit log: one row per staff mutation in the same transaction, immutable
(privilege AND trigger, tested separately), tamper-evident hash chain,
linear under concurrency, filters + keyset pagination."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import AdminAuditLog
from app.services import admin, audit
from app.services.audit import Actor, RequestMeta
from tests.conftest import ADMIN, make_client
from tests.helpers import csrf, get_user, make_staff, register, staff_login, user_version

REASON = "Chargeback dispute, ticket #42"


async def rows(ctx) -> list[AdminAuditLog]:  # noqa: ANN001
    async with ctx.sessionmaker() as s:
        return list((await s.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id))).all())


async def mutation_rows(ctx) -> list[AdminAuditLog]:  # noqa: ANN001
    return [r for r in await rows(ctx) if r.category != "auth" and r.category != "staff"]


@pytest.fixture
async def setup(app, ctx, client, desktop_http):  # noqa: ANN001, ANN201
    from tests.helpers import Desktop, verified_user

    body = await verified_user(client, ctx)
    d = Desktop()
    await d.link(client, desktop_http)
    a = make_client(app, ADMIN, ADMIN)
    staff = await make_staff(ctx, "super_admin")
    await staff_login(a, ctx, staff)
    detail = (await a.get(f"/admin/v1/users/{body['user']['id']}")).json()
    yield {"a": a, "uid": body["user"]["id"], "did": detail["devices"][0]["id"], "staff": staff}
    await a.aclose()


async def test_every_mutation_writes_exactly_one_row(ctx, setup):
    a, uid, did, staff = setup["a"], setup["uid"], setup["did"], setup["staff"]
    calls = [
        ("POST", f"/admin/v1/users/{uid}/status", {"action": "pause"}, "user.pause", "account"),
        ("POST", f"/admin/v1/users/{uid}/status", {"action": "unlock"}, "user.unlock", "account"),
        ("POST", f"/admin/v1/users/{uid}/devices/{did}/revoke", {}, "device.revoke", "device"),
        ("POST", f"/admin/v1/users/{uid}/devices/{did}/reinstate", {}, "device.reinstate", "device"),
        ("PATCH", f"/admin/v1/users/{uid}/entitlements", {"subscription_status": "comped"}, "subscription.update", "entitlement"),
        ("PATCH", f"/admin/v1/users/{uid}/entitlements", {"device_seat_limit": 4}, "seat_limit.update", "entitlement"),
        ("PATCH", f"/admin/v1/users/{uid}/entitlements", {"story_cloud_quota": 7}, "quota.update", "entitlement"),
        ("POST", f"/admin/v1/users/{uid}/status", {"action": "lockout"}, "user.lockout", "account"),
        ("POST", f"/admin/v1/users/{uid}/status", {"action": "reactivate"}, "user.reactivate", "account"),
    ]
    for method, url, body, action, category in calls:
        before = len(await mutation_rows(ctx))
        v = await user_version(a, uid)
        r = await a.request(method, url, json={**body, "reason": REASON, "expected_version": v}, headers=csrf(a))
        assert r.status_code == 200, r.text
        new = (await mutation_rows(ctx))[before:]
        assert len(new) == 1, action
        row = new[0]
        assert (row.action, row.category, row.reason) == (action, category, REASON)
        assert row.staff_id == staff.id and row.actor_email == staff.email and row.actor_role == "super_admin"
        assert str(row.target_user_id) == uid
        assert row.before_state and row.after_state and row.request_id and row.ip
        if category == "device":
            assert str(row.target_device_id) == did
    lock = [r for r in await mutation_rows(ctx) if r.action == "user.lockout"][0]
    assert lock.before_state["account_status"] == "active" and lock.after_state["account_status"] == "locked_out"
    assert lock.after_state["session_epoch"] == lock.before_state["session_epoch"] + 1
    assert "@" not in str(lock.before_state) + str(lock.after_state)  # no PII in state snapshots


async def test_multi_category_patch_writes_one_row_per_category(ctx, setup):
    a, uid = setup["a"], setup["uid"]
    v = await user_version(a, uid)
    r = await a.patch(
        f"/admin/v1/users/{uid}/entitlements",
        json={"subscription_status": "past_due", "device_seat_limit": 3, "reason": REASON, "expected_version": v},
        headers=csrf(a),
    )
    assert r.status_code == 200
    assert sorted(x["action"] for x in r.json()["audit"]) == ["seat_limit.update", "subscription.update"]
    sub = [x for x in r.json()["audit"] if x["action"] == "subscription.update"][0]
    assert sub["after_state"]["subscription_status"] == "past_due" and sub["after_state"]["past_due_since"]


async def test_audit_insert_failure_rolls_back_the_change(ctx, setup, monkeypatch):
    a, uid = setup["a"], setup["uid"]

    async def broken(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(audit, "append", broken)
    v = await user_version(a, uid)
    with pytest.raises(RuntimeError):
        await a.post(f"/admin/v1/users/{uid}/status", json={"action": "freeze", "reason": REASON, "expected_version": v}, headers=csrf(a))
    u = await get_user(ctx, uid)
    assert u.account_status == "active" and u.version == v


async def test_db_check_rejects_short_reason_even_bypassing_api(ctx):
    async with ctx.sessionmaker() as s:
        await audit.append(s, now=ctx.clock.now(), actor=Actor.cli("t"), category="auth", action="staff.login", reason=None, meta=RequestMeta())
        await s.commit()
    async with ctx.sessionmaker() as s:
        with pytest.raises(Exception, match="ck_admin_audit_logs_reason"):
            await audit.append(s, now=ctx.clock.now(), actor=Actor.cli("t"), category="account", action="user.pause", reason="short", meta=RequestMeta())


@pytest.mark.parametrize("stmt", ["UPDATE admin_audit_logs SET reason = 'tampered reason here'", "DELETE FROM admin_audit_logs", "TRUNCATE admin_audit_logs"])
async def test_app_role_lacks_privileges(ctx, setup, stmt):
    async with ctx.engine.connect() as c:
        with pytest.raises(Exception, match="permission denied"):
            await c.execute(text(stmt))


@pytest.mark.parametrize("stmt", ["UPDATE admin_audit_logs SET reason = 'tampered reason here'", "DELETE FROM admin_audit_logs", "TRUNCATE admin_audit_logs"])
async def test_trigger_blocks_even_the_owner(ctx, setup, owner_engine: AsyncEngine, stmt):
    async with owner_engine.connect() as c:
        with pytest.raises(Exception, match="append-only"):
            await c.execute(text(stmt))


async def test_chain_verifies_and_detects_tampering(ctx, setup, owner_engine: AsyncEngine):
    a = setup["a"]
    for q in ("pause", "unlock", "freeze"):
        v = await user_version(a, setup["uid"])
        await a.post(f"/admin/v1/users/{setup['uid']}/status", json={"action": q, "reason": REASON, "expected_version": v}, headers=csrf(a))
    good = (await a.get("/admin/v1/audit-logs/verify-chain")).json()
    assert good["ok"] is True and good["checked"] == len(await rows(ctx))

    victim = [r for r in await rows(ctx) if r.action == "user.unlock"][0]
    # A superuser-ish owner disables the trigger and edits history...
    async with owner_engine.begin() as c:
        await c.execute(text("ALTER TABLE admin_audit_logs DISABLE TRIGGER USER"))
        await c.execute(text("UPDATE admin_audit_logs SET reason = 'nothing to see here' WHERE id = :i"), {"i": victim.id})
        await c.execute(text("ALTER TABLE admin_audit_logs ENABLE TRIGGER USER"))
    bad = (await a.get("/admin/v1/audit-logs/verify-chain")).json()
    assert bad["ok"] is False and bad["first_broken_id"] == victim.id and "modified" in bad["problem"]


async def test_chain_detects_deleted_row(ctx, setup, owner_engine: AsyncEngine):
    a = setup["a"]
    for q in ("pause", "unlock"):
        v = await user_version(a, setup["uid"])
        await a.post(f"/admin/v1/users/{setup['uid']}/status", json={"action": q, "reason": REASON, "expected_version": v}, headers=csrf(a))
    all_rows = await rows(ctx)
    middle = all_rows[len(all_rows) // 2]
    assert middle.id != all_rows[-1].id
    async with owner_engine.begin() as c:
        await c.execute(text("ALTER TABLE admin_audit_logs DISABLE TRIGGER USER"))
        await c.execute(text("DELETE FROM admin_audit_logs WHERE id = :i"), {"i": middle.id})
        await c.execute(text("ALTER TABLE admin_audit_logs ENABLE TRIGGER USER"))
    bad = (await a.get("/admin/v1/audit-logs/verify-chain")).json()
    assert bad["ok"] is False and bad["first_broken_id"] > middle.id and "removed" in bad["problem"]


async def test_concurrent_writes_keep_chain_linear(ctx):
    async def one(i: int) -> None:
        async with ctx.sessionmaker() as s:
            await audit.append(s, now=ctx.clock.now(), actor=Actor.cli(f"w{i}"), category="system",
                               action="system.test", reason=f"concurrency test row {i:03d}", meta=RequestMeta())
            await asyncio.sleep(0)  # widen the race window while holding the lock
            await s.commit()

    await asyncio.gather(*(one(i) for i in range(25)))
    all_rows = await rows(ctx)
    assert len(all_rows) == 25
    for prev, cur in zip(all_rows, all_rows[1:], strict=False):
        assert cur.prev_hash == prev.entry_hash
    async with ctx.sessionmaker() as s:
        assert (await audit.verify_chain(s)).ok


async def test_filters_pagination_and_own_entries_only(app, ctx, client):
    uid = (await register(client))["user"]["id"]
    boss = await make_staff(ctx, "super_admin")
    sup = await make_staff(ctx, "support")
    async with make_client(app, ADMIN, ADMIN) as b, make_client(app, ADMIN, ADMIN) as s:
        await staff_login(b, ctx, boss)
        await staff_login(s, ctx, sup)
        for client_, action in ((b, "pause"), (s, "unlock"), (b, "freeze"), (s, "unlock")):
            v = await user_version(b, uid)
            r = await client_.post(f"/admin/v1/users/{uid}/status", json={"action": action, "reason": REASON, "expected_version": v}, headers=csrf(client_))
            assert r.status_code == 200, r.text
        everything = (await b.get("/admin/v1/audit-logs", params={"limit": 200})).json()["items"]
        mine = (await s.get("/admin/v1/audit-logs", params={"limit": 200})).json()["items"]
        assert {e["staff_id"] for e in mine} == {str(sup.id)}
        assert len(everything) > len(mine)
        assert [e["action"] for e in (await b.get("/admin/v1/audit-logs", params={"category": "account"})).json()["items"]] == [
            "user.unlock", "user.freeze", "user.unlock", "user.pause"
        ]
        assert len((await b.get("/admin/v1/audit-logs", params={"action": "user.unlock", "target_user": uid})).json()["items"]) == 2
        assert len((await b.get("/admin/v1/audit-logs", params={"actor": sup.email, "category": "account"})).json()["items"]) == 2
        # Keyset pagination over all entries.
        ids, cursor = [], None
        while True:
            page = (await b.get("/admin/v1/audit-logs", params={"limit": 3, **({"cursor": cursor} if cursor else {})})).json()
            ids += [e["id"] for e in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert ids == sorted(ids, reverse=True) and len(ids) == len(everything)
        # Recent audit on user detail follows the same visibility rule.
        detail = (await s.get(f"/admin/v1/users/{uid}")).json()
        assert {e["staff_id"] for e in detail["recent_audit"]} == {str(sup.id)}


async def test_staff_service_actions_audited_with_cli_actor(ctx):
    boss = await make_staff(ctx, "super_admin")
    await make_staff(ctx, "super_admin", email="second@cbg.example.com")
    async with ctx.sessionmaker() as s:
        await admin.disable_staff(ctx, s, Actor.cli("ops"), email="second@cbg.example.com", reason="Offboarded after review")
    staff_rows = [r for r in await rows(ctx) if r.category == "staff"]
    assert [r.action for r in staff_rows] == ["staff.create", "staff.create", "staff.disable"]
    assert staff_rows[-1].actor_email == "cli:ops" and staff_rows[-1].staff_id is None
    assert boss
