"""Account binding (``X-CBG-Expect-User``): a client that names the account it
expects is refused with 409 ``account_mismatch`` when the session belongs to
someone else, before anything is written to the database or the vault."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select

from app.db.models import AuthSession, Project
from tests.conftest import BRANCH_ORIGIN
from tests.helpers import Desktop, SyncClient, csrf, register, verified_user

HDR = "X-CBG-Expect-User"


async def projects(owner_engine) -> int:  # noqa: ANN001
    async with owner_engine.connect() as c:
        return await c.scalar(select(func.count()).select_from(Project))


def mismatch(r) -> bool:  # noqa: ANN001
    return r.status_code == 409 and r.json()["code"] == "account_mismatch"


async def test_cors_preflight_allows_expect_user_header(client):
    r = await client.options(
        "/api/v1/me",
        headers={
            "Origin": BRANCH_ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-cbg-expect-user",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == BRANCH_ORIGIN
    assert "x-cbg-expect-user" in r.headers["access-control-allow-headers"].lower()


async def test_me_accepts_matching_and_refuses_other_accounts(client):
    uid = (await register(client))["user"]["id"]
    assert (await client.get("/api/v1/me")).status_code == 200  # header absent: unchanged
    assert (await client.get("/api/v1/me", headers={HDR: uid})).status_code == 200
    assert (await client.get("/api/v1/me", headers={HDR: uid.upper()})).status_code == 200
    assert mismatch(await client.get("/api/v1/me", headers={HDR: str(uuid.uuid4())}))
    assert mismatch(await client.get("/api/v1/me", headers={HDR: "not-a-user-id"}))
    assert mismatch(await client.get("/api/v1/me", headers={HDR: ""}))


async def test_mismatch_blocks_profile_write(client):
    await register(client)
    r = await client.patch("/api/v1/me", json={"pen_name": "Intruder"}, headers={**csrf(client), HDR: str(uuid.uuid4())})
    assert mismatch(r)
    assert (await client.get("/api/v1/me")).json()["creator_stamp"]["pen_name"] != "Intruder"


async def test_mismatch_blocks_web_sync_before_any_write(client, owner_engine):
    uid = (await register(client))["user"]["id"]
    body = {"project_key": "k1", "kind": "story", "title": "t"}
    web = SyncClient(client)
    assert mismatch(await web.call("POST", "/api/v1/sync/projects", json=body, headers={HDR: str(uuid.uuid4())}))
    assert mismatch(await web.call("GET", "/api/v1/sync/projects", headers={HDR: str(uuid.uuid4())}))
    assert await projects(owner_engine) == 0
    r = await web.call("POST", "/api/v1/sync/projects", json=body, headers={HDR: uid})
    assert r.status_code == 201
    assert await projects(owner_engine) == 1


async def test_mismatch_blocks_device_bearer_sync(client, desktop_http, ctx, owner_engine):
    uid = (await verified_user(client, ctx))["user"]["id"]
    d = Desktop()
    assert (await d.link(client, desktop_http)).status_code == 200
    sc = SyncClient(desktop_http, token=d.access_token)
    body = {"project_key": "k2", "kind": "story", "title": "t"}
    assert mismatch(await sc.call("POST", "/api/v1/sync/projects", json=body, headers={HDR: str(uuid.uuid4())}))
    assert await projects(owner_engine) == 0
    assert (await sc.call("GET", "/api/v1/sync/projects", headers={HDR: uid})).status_code == 200


async def test_mismatch_refuses_refresh_without_rotating(client, ctx):
    uid = (await register(client))["user"]["id"]
    rt = client.cookies.get("cbg_rt")
    r = await client.post("/api/v1/auth/refresh", headers={**csrf(client), HDR: str(uuid.uuid4())})
    assert mismatch(r)
    assert client.cookies.get("cbg_rt") == rt
    async with ctx.sessionmaker() as s:
        live = await s.scalar(select(func.count()).select_from(AuthSession).where(AuthSession.revoked_at.is_(None)))
    assert live == 1
    assert (await client.post("/api/v1/auth/refresh", headers={**csrf(client), HDR: uid})).status_code == 200


async def test_logout_is_never_blocked(client):
    await register(client)
    r = await client.post("/api/v1/auth/logout", headers={**csrf(client), HDR: str(uuid.uuid4())})
    assert r.status_code == 204
    assert (await client.get("/api/v1/me")).status_code == 401
