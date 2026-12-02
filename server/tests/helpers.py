"""Shared test helpers, including a fake desktop client built on the REAL
branch_core (PKCE + device id hash + lease verification)."""

from __future__ import annotations

import io
import json
import secrets
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import branch_core
import httpx
from sqlalchemy import select

from app.context import AppContext
from app.db.models import User
from app.security import totp
from app.security.tokens import pkce_s256
from app.services import admin
from app.services.audit import Actor
from app.services.mailer import OutboxMailer

PASSWORD = "correct horse battery"
STAFF_PASSWORD = "staff password 123"


def csrf(client: httpx.AsyncClient) -> dict[str, str]:
    for cookie in client.cookies.jar:
        if cookie.name in ("cbg_csrf", "__Host-cbg_staff_csrf"):
            return {"X-CBG-CSRF": cookie.value or ""}
    return {}


async def register(
    client: httpx.AsyncClient, email: str | None = None, password: str = PASSWORD, name: str = "Ada Writer"
) -> dict[str, Any]:
    email = email or f"user-{uuid.uuid4().hex[:10]}@example.com"
    r = await client.post("/api/v1/auth/register", json={"email": email, "password": password, "display_name": name})
    assert r.status_code == 201, r.text
    return r.json()


async def verify_email(client: httpx.AsyncClient, ctx: AppContext, email: str) -> None:
    assert isinstance(ctx.mailer, OutboxMailer)
    token = [m for m in ctx.mailer.outbox if m.to == email and m.kind == "verify_email"][-1].token
    r = await client.post("/api/v1/auth/email/verify", json={"token": token})
    assert r.status_code == 204, r.text


async def verified_user(client: httpx.AsyncClient, ctx: AppContext, **kw: Any) -> dict[str, Any]:
    body = await register(client, **kw)
    await verify_email(client, ctx, body["user"]["email"])
    return body


async def get_user(ctx: AppContext, user_id: str | uuid.UUID) -> User:
    async with ctx.sessionmaker() as s:
        u = await s.scalar(select(User).where(User.id == uuid.UUID(str(user_id))))
        assert u is not None
        return u


@dataclass
class Desktop:
    """A fake Branch desktop install on one machine."""

    machine_id: str = field(default_factory=lambda: f"MACHINE-{uuid.uuid4().hex[:8]}")
    app_id: str = "branch"
    name: str = "Ada's laptop"
    platform: str = "windows"
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    state: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    device_token: str | None = None
    lease: str | None = None
    access_token: str | None = None

    @property
    def device_id_hash(self) -> str:
        return branch_core.derive_device_id_hash(self.app_id, self.machine_id)

    def authorize_body(self, **over: Any) -> dict[str, Any]:
        body = {
            "app_id": self.app_id,
            "redirect_uri": "branch://auth-callback",
            "code_challenge": pkce_s256(self.verifier),
            "code_challenge_method": "S256",
            "device_id_hash": self.device_id_hash,
            "device_name": self.name,
            "platform": self.platform,
            "state": self.state,
        }
        body.update(over)
        return body

    async def authorize(self, web: httpx.AsyncClient, **over: Any) -> httpx.Response:
        return await web.post("/api/v1/device/authorize", json=self.authorize_body(**over), headers=csrf(web))

    def code_from(self, r: httpx.Response) -> str:
        assert r.status_code == 200, r.text
        redirect = r.json()["redirect_to"]
        assert redirect.startswith("branch://auth-callback?")
        params = dict(p.split("=", 1) for p in redirect.split("?", 1)[1].split("&"))
        assert params["state"] == self.state  # the desktop checks state
        return params["code"]

    async def activate(self, http: httpx.AsyncClient, code: str, **over: Any) -> httpx.Response:
        body = {"code": code, "code_verifier": self.verifier, "device_id_hash": self.device_id_hash, **over}
        r = await http.post("/api/v1/device/activate", json=body)
        if r.status_code == 200:
            self.device_token = r.json()["device_token"]
            self.lease = r.json()["lease"]
            self.access_token = r.json()["access_token"]
        return r

    async def link(self, web: httpx.AsyncClient, http: httpx.AsyncClient) -> httpx.Response:
        return await self.activate(http, self.code_from(await self.authorize(web)))

    async def refresh(self, http: httpx.AsyncClient, token: str | None = None) -> httpx.Response:
        r = await http.post(
            "/api/v1/device/refresh",
            json={"device_token": token or self.device_token, "device_id_hash": self.device_id_hash, "app_id": self.app_id},
        )
        if r.status_code == 200:
            self.device_token = r.json()["device_token"]
            self.lease = r.json()["lease"]
            self.access_token = r.json()["access_token"]
        return r

    def verify(self, ctx: AppContext, token: str, now: datetime) -> Any:
        return branch_core.verify_device_license_lease(
            token, self.device_id_hash, ctx.license_public_key, now, expected_app_id=self.app_id
        )


@dataclass
class StaffCreds:
    email: str
    password: str
    secret: str
    role: str
    id: uuid.UUID


async def make_staff(ctx: AppContext, role: str, email: str | None = None) -> StaffCreds:
    email = email or f"{role}-{uuid.uuid4().hex[:6]}@cbg.example.com"
    async with ctx.sessionmaker() as s:
        new = await admin.create_staff(
            ctx,
            s,
            Actor.cli("pytest"),
            email=email,
            display_name=f"Test {role}",
            password=STAFF_PASSWORD,
            role=role,
            with_totp=True,
            reason="test fixture staff account",
        )
    assert new.totp_secret is not None
    return StaffCreds(email, STAFF_PASSWORD, new.totp_secret, role, new.staff.id)


async def staff_login(admin_client: httpx.AsyncClient, ctx: AppContext, creds: StaffCreds) -> httpx.Response:
    r = await admin_client.post(
        "/admin/v1/auth/login",
        json={"email": creds.email, "password": creds.password, "totp_code": totp.code_at(creds.secret, ctx.clock.now())},
    )
    assert r.status_code == 200, r.text
    # Each login consumes a TOTP step; move the clock so the next login can reuse codes.
    ctx.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
    return r


async def user_version(admin_client: httpx.AsyncClient, user_id: str) -> int:
    r = await admin_client.get(f"/admin/v1/users/{user_id}")
    assert r.status_code == 200, r.text
    return r.json()["version"]


# ------------------------------------------------------------------ Phase 02 --

FIXTURES = Path(__file__).resolve().parents[2] / "crates" / "branch_core" / "test-vectors" / "fixtures"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def branch_files(data: bytes) -> dict[str, bytes]:
    zf = zipfile.ZipFile(io.BytesIO(data))
    return {i.filename: zf.read(i.filename) for i in zf.infolist() if not i.is_dir()}


def build_branch(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), files["mimetype"], compress_type=zipfile.ZIP_STORED)
        for path, data in files.items():
            if path != "mimetype":
                zf.writestr(path, data)
    return buf.getvalue()


def edit_branch(data: bytes, *, save: str = "save_edit", files: dict[str, bytes | None] | None = None,
                record: tuple[str, str, str, dict] | None = None) -> bytes:
    """A Branch-like save: new save_id, replaced/removed files, or one record patched."""
    out = branch_files(data)
    manifest = json.loads(out["manifest.json"])
    manifest["save_id"] = save
    for path, content in (files or {}).items():
        if content is None:
            out.pop(path, None)
        else:
            out[path] = content
    if record:
        path, table, key, patch = record
        doc = json.loads(out[path])
        doc["tables"][table][key].update(patch)
        out[path] = json.dumps(doc, indent=2, sort_keys=True).encode()
    out["manifest.json"] = json.dumps(manifest, indent=2, sort_keys=True).encode()
    return build_branch(out)


class SyncClient:
    """A fake Branch sync client: real branch_core for hashing, HTTP for the API."""

    def __init__(self, http: httpx.AsyncClient, *, token: str | None = None) -> None:
        self.http = http
        self.token = token
        self.base = 0
        self.project_id: str | None = None

    def headers(self) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        return {**h, **csrf(self.http)}

    async def call(self, method: str, url: str, **kw: Any) -> httpx.Response:
        return await self.http.request(method, url, headers={**self.headers(), **kw.pop("headers", {})}, **kw)

    async def create(self, data: bytes, title: str = "My Novel") -> httpx.Response:
        insp = branch_core.inspect_branch(data)
        r = await self.call("POST", "/api/v1/sync/projects", json={
            "project_key": insp["manifest"]["project_id"], "kind": insp["manifest"]["kind"], "title": title,
            "story_count": insp["story_count"],
        })
        if r.status_code in (200, 201):
            self.project_id = r.json()["id"]
            self.base = r.json()["head_revision"]
        return r

    async def upload(self, data: bytes) -> list[str]:
        insp = branch_core.inspect_branch(data)
        files = branch_files(data)
        hashes = [bytes(e["sha256"]).hex() for e in insp["entries"]]
        r = await self.call("POST", "/api/v1/sync/blobs/missing", json={"hashes": hashes})
        assert r.status_code == 200, r.text
        missing = r.json()["missing"]
        for e in insp["entries"]:
            h = bytes(e["sha256"]).hex()
            if h in missing:
                put = await self.call("PUT", f"/api/v1/sync/blobs/{h}", content=files[e["path"]],
                                      headers={"Content-Type": "application/octet-stream"})
                assert put.status_code == 200, put.text
        return missing

    async def push(self, data: bytes, *, base: int | None = None, key: uuid.UUID | None = None) -> httpx.Response:
        await self.upload(data)
        insp = branch_core.inspect_branch(data)
        r = await self.call("POST", f"/api/v1/sync/projects/{self.project_id}/revisions", json={
            "base_revision": self.base if base is None else base,
            "idempotency_key": str(key or uuid.uuid4()),
            "root_hash": bytes(insp["content_root"]).hex(),
            "entries": [{"path": e["path"], "sha256": bytes(e["sha256"]).hex(), "size": e["size"]} for e in insp["entries"]],
        })
        if r.status_code in (200, 201):
            self.base = r.json()["revision"]
        return r
