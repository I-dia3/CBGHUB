"""Customer auth: registration atomicity, login/throttle, cookies, CSRF,
refresh rotation + reuse detection, logout, email verification, reset."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from argon2 import PasswordHasher
from sqlalchemy import func, select

from app.db.models import AuthSession, CreatorStamp, User
from app.services import stamps
from tests.conftest import API, BRANCH_ORIGIN, make_client
from tests.helpers import PASSWORD, csrf, get_user, register


def cookie_headers(r) -> dict[str, str]:  # noqa: ANN001
    return {c.split("=", 1)[0]: c for c in r.headers.get_list("set-cookie")}


async def count(ctx, model) -> int:  # noqa: ANN001
    async with ctx.sessionmaker() as s:
        return await s.scalar(select(func.count()).select_from(model))


async def test_register_creates_user_trial_and_stamp(client, ctx, clock):
    body = await register(client, email="Ada@Example.com")
    u = body["user"]
    assert u["email"] == "ada@example.com"
    assert u["account_status"] == "active" and u["subscription_status"] == "trial"
    assert u["device_seat_limit"] == 2 and u["story_cloud_quota"] == 3
    assert body["creator_stamp"]["creator_stamp_id"].startswith("CBG-")
    assert body["creator_stamp"]["pen_name"] == "Ada Writer"
    assert body["entitlement"]["entitled"] is True
    user = await get_user(ctx, u["id"])
    assert user.trial_ends_at == clock.now() + timedelta(days=14)
    assert user.password_hash.startswith("$argon2id$")


async def test_register_is_atomic_on_stamp_failure(app, ctx, monkeypatch):
    def boom():  # noqa: ANN202
        raise RuntimeError("keygen failed")

    monkeypatch.setattr(stamps, "generate_keypair", boom)
    async with make_client(app, API, "https://cbg.localhost") as c:
        with pytest.raises(RuntimeError):
            await c.post(
                "/api/v1/auth/register", json={"email": "x@example.com", "password": PASSWORD, "display_name": "X"}
            )
    assert await count(ctx, User) == 0
    assert await count(ctx, CreatorStamp) == 0
    assert await count(ctx, AuthSession) == 0


async def test_duplicate_email(client):
    await register(client, email="dup@example.com")
    r = await client.post(
        "/api/v1/auth/register", json={"email": "DUP@example.com", "password": PASSWORD, "display_name": "Y"}
    )
    assert r.status_code == 409 and r.json()["code"] == "email_taken"


@pytest.mark.parametrize(
    "body",
    [
        {"email": "a@example.com", "password": "short", "display_name": "A"},
        {"email": "not-an-email", "password": PASSWORD, "display_name": "A"},
        {"email": "a@example.com", "password": PASSWORD, "display_name": ""},
        {"email": "a@example.com", "password": PASSWORD, "display_name": "A", "role": "admin"},
    ],
)
async def test_register_validation_never_echoes_input(client, body):
    r = await client.post("/api/v1/auth/register", json=body)
    assert r.status_code == 422
    assert PASSWORD not in r.text and "short" not in r.text.replace("string_too_short", "")


async def test_cookie_attributes(client):
    r = await client.post(
        "/api/v1/auth/register", json={"email": "c@example.com", "password": PASSWORD, "display_name": "C"}
    )
    cookies = cookie_headers(r)
    at, rt, cs = cookies["cbg_at"].lower(), cookies["cbg_rt"].lower(), cookies["cbg_csrf"].lower()
    for c in (at, rt, cs):
        assert "secure" in c and "samesite=lax" in c and "domain=.cbg.localhost" in c
    assert "httponly" in at and "path=/;" in at + ";"
    assert "httponly" in rt and "path=/api/v1/auth" in rt
    assert "httponly" not in cs  # JS-readable double-submit token


async def test_login_success_failure_and_generic_errors(client):
    await register(client, email="l@example.com")
    client.cookies.clear()
    bad = await client.post("/api/v1/auth/login", json={"email": "l@example.com", "password": "wrong password"})
    unknown = await client.post("/api/v1/auth/login", json={"email": "nobody@example.com", "password": "wrong password"})
    assert bad.status_code == unknown.status_code == 401
    assert bad.json() == unknown.json()  # no account enumeration
    ok = await client.post("/api/v1/auth/login", json={"email": "L@example.com", "password": PASSWORD})
    assert ok.status_code == 200 and ok.json()["creator_stamp"]["creator_stamp_id"].startswith("CBG-")
    assert (await client.get("/api/v1/me")).status_code == 200


async def test_login_throttle_with_backoff(client, clock):
    await register(client, email="t@example.com")
    for _ in range(5):
        r = await client.post("/api/v1/auth/login", json={"email": "t@example.com", "password": "nope nope nope"})
        assert r.status_code == 401
    r = await client.post("/api/v1/auth/login", json={"email": "t@example.com", "password": PASSWORD})
    assert r.status_code == 429 and r.json()["code"] == "throttled" and int(r.headers["retry-after"]) > 0
    clock.advance(timedelta(seconds=31))
    assert (await client.post("/api/v1/auth/login", json={"email": "t@example.com", "password": PASSWORD})).status_code == 200


async def test_rehash_on_login_when_params_change(client, ctx):
    body = await register(client, email="r@example.com")
    weak = PasswordHasher(time_cost=1, memory_cost=512, parallelism=1).hash(PASSWORD)
    async with ctx.sessionmaker() as s:
        u = await s.get(User, uuid.UUID(body["user"]["id"]))
        u.password_hash = weak
        await s.commit()
    assert (await client.post("/api/v1/auth/login", json={"email": "r@example.com", "password": PASSWORD})).status_code == 200
    u = await get_user(ctx, body["user"]["id"])
    assert u.password_hash != weak and "m=1024" in u.password_hash


async def test_origin_and_csrf_enforced(app, client):
    await register(client)
    # Missing CSRF header on a cookie-authenticated unsafe request.
    assert (await client.post("/api/v1/auth/logout")).json()["code"] == "csrf_failed"
    # Wrong CSRF value.
    assert (await client.post("/api/v1/auth/logout", headers={"X-CBG-CSRF": "x" * 22})).status_code == 403
    # Foreign origin, even with the right token.
    r = await client.post("/api/v1/auth/logout", headers={**csrf(client), "Origin": "https://evil.example"})
    assert r.json()["code"] == "bad_origin"
    # Login CSRF: unknown origin rejected before credentials are checked.
    async with make_client(app, API, "https://evil.example") as evil:
        r = await evil.post("/api/v1/auth/login", json={"email": "a@example.com", "password": PASSWORD})
        assert r.status_code == 403 and r.json()["code"] == "bad_origin"
    # Branch web origin is allowed.
    r = await client.post("/api/v1/auth/logout", headers={**csrf(client), "Origin": BRANCH_ORIGIN})
    assert r.status_code == 204


async def test_cors_exact_origin_never_wildcard(client):
    r = await client.options(
        "/api/v1/me", headers={"Origin": BRANCH_ORIGIN, "Access-Control-Request-Method": "GET"}
    )
    assert r.headers["access-control-allow-origin"] == BRANCH_ORIGIN
    assert r.headers["access-control-allow-credentials"] == "true"
    r = await client.options("/api/v1/me", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in r.headers


async def test_refresh_rotation_and_reuse_detection(client, clock):
    await register(client)
    old_rt = client.cookies.get("cbg_rt")
    r1 = await client.post("/api/v1/auth/refresh", headers=csrf(client))
    assert r1.status_code == 200
    new_rt = client.cookies.get("cbg_rt")
    assert new_rt != old_rt
    # Replaying the superseded token revokes the whole session.
    client.cookies.set("cbg_rt", old_rt, domain=".cbg.localhost", path="/api/v1/auth")
    r2 = await client.post("/api/v1/auth/refresh", headers=csrf(client))
    assert r2.status_code == 401
    client.cookies.set("cbg_rt", new_rt, domain=".cbg.localhost", path="/api/v1/auth")
    r3 = await client.post("/api/v1/auth/refresh", headers=csrf(client))
    assert r3.status_code == 401  # the legitimate token died with the session
    assert (await client.get("/api/v1/me")).status_code == 401


async def test_access_token_expires_and_refresh_restores(client, clock):
    await register(client)
    clock.advance(timedelta(minutes=16))
    assert (await client.get("/api/v1/me")).status_code == 401
    assert (await client.post("/api/v1/auth/refresh", headers=csrf(client))).status_code == 200
    assert (await client.get("/api/v1/me")).status_code == 200


async def test_logout_revokes_session(client):
    await register(client)
    at = client.cookies.get("cbg_at")
    assert (await client.post("/api/v1/auth/logout", headers=csrf(client))).status_code == 204
    client.cookies.set("cbg_at", at, domain=".cbg.localhost")
    assert (await client.get("/api/v1/me")).status_code == 401


async def test_email_verification_flow(client, ctx, outbox):
    body = await register(client, email="v@example.com")
    assert body["user"]["email_verified"] is False
    mail = outbox.outbox[-1]
    assert mail.kind == "verify_email" and mail.token in mail.body
    assert (await client.post("/api/v1/auth/email/verify", json={"token": mail.token})).status_code == 204
    assert (await client.get("/api/v1/me")).json()["user"]["email_verified"] is True
    again = await client.post("/api/v1/auth/email/verify", json={"token": mail.token})
    assert again.status_code == 400 and again.json()["code"] == "invalid_token"


async def test_password_reset_flow(client, ctx, outbox, clock):
    await register(client, email="p@example.com")
    other = await client.post("/api/v1/auth/password/forgot", json={"email": "nobody@example.com"})
    r = await client.post("/api/v1/auth/password/forgot", json={"email": "p@example.com"})
    assert other.status_code == r.status_code == 202
    token = [m for m in outbox.outbox if m.kind == "reset_password"][-1].token
    assert (await client.post("/api/v1/auth/password/reset", json={"token": token, "password": "a brand new password"})).status_code == 204
    assert (await client.get("/api/v1/me")).status_code == 401  # all sessions revoked
    assert (await client.post("/api/v1/auth/login", json={"email": "p@example.com", "password": PASSWORD})).status_code == 401
    assert (
        await client.post("/api/v1/auth/login", json={"email": "p@example.com", "password": "a brand new password"})
    ).status_code == 200
    # Expired / reused tokens fail.
    assert (await client.post("/api/v1/auth/password/reset", json={"token": token, "password": "another password!"})).status_code == 400
    await client.post("/api/v1/auth/password/forgot", json={"email": "p@example.com"})
    late = [m for m in outbox.outbox if m.kind == "reset_password"][-1].token
    clock.advance(timedelta(hours=2))
    assert (await client.post("/api/v1/auth/password/reset", json={"token": late, "password": "another password!"})).status_code == 400


async def test_pen_name_update(client):
    await register(client)
    r = await client.patch("/api/v1/me", json={"pen_name": "A. Quill"}, headers=csrf(client))
    assert r.status_code == 200 and r.json()["creator_stamp"]["pen_name"] == "A. Quill"


async def test_oauth_routes_flagged_off(client):
    assert (await client.get("/api/v1/auth/oauth/google/start")).status_code == 404


async def test_sensitive_responses_not_cached(client):
    r = await client.post("/api/v1/auth/login", json={"email": "z@example.com", "password": "whatever pw"})
    assert r.headers["cache-control"] == "no-store"
