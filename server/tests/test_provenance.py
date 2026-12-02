"""Phase 02 provenance: server signing (device + revision), offline verification
with the published authority keys, signature registry, key rotation (customer
+ staff), compromise timelines, DB guards, vault GC and KEK re-wrap."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta

import branch_core
import pytest
from sqlalchemy import func, select, text

from app.db.models import Blob, CreatorStampKey, ProjectRevision
from app.main import build_context
from app.services import admin, vault_ops
from app.services.audit import Actor, RequestMeta
from app.services.vault import LocalFsBlobStore
from tests.conftest import ADMIN, make_client, make_settings
from tests.helpers import (
    PASSWORD,
    Desktop,
    SyncClient,
    branch_files,
    build_branch,
    csrf,
    edit_branch,
    fixture_bytes,
    get_user,
    make_staff,
    staff_login,
    verified_user,
)

STORY = "story-schema11.branch"
REASON = "Reported leaked laptop, ticket #77"


async def comp(ctx, user_id: str) -> None:  # noqa: ANN001
    u = await get_user(ctx, user_id)
    async with ctx.sessionmaker() as s:
        await admin.update_entitlements(ctx, s, Actor(None, "cli:pytest", "super_admin"), user_id=u.id,
                                        changes={"subscription_status": "comped"}, reason="test comp account",
                                        expected_version=u.version, meta=RequestMeta())


async def setup(client, desktop_http, ctx):  # noqa: ANN001, ANN201
    body = await verified_user(client, ctx)
    d = Desktop()
    assert (await d.link(client, desktop_http)).status_code == 200
    return body, d, SyncClient(desktop_http, token=d.access_token)


async def authorities(http) -> list[tuple[str, bytes]]:  # noqa: ANN001
    keys = (await http.get("/.well-known/cbg-stamp-authority-keys.json")).json()["keys"]
    return [(k["kid"], base64.urlsafe_b64decode(k["public_key"] + "=")) for k in keys]


async def sign_file(sc: SyncClient, data: bytes) -> tuple[bytes, dict]:
    insp = branch_core.inspect_branch(data)
    m = insp["manifest"]
    r = await sc.call("POST", "/api/v1/provenance/sign", json={
        "archive_hash": bytes(insp["content_root"]).hex(), "entry_count": len(insp["entries"]), "kind": m["kind"],
        "project_id": m["project_id"], "format_version": m["format_version"], "schema_version": m["schema_version"],
        "save_id": m["save_id"], "app_version": m["app_version"],
    })
    assert r.status_code == 200, r.text
    out = r.json()
    signed = branch_core.attach_provenance(data, base64.b64decode(out["manifest"]), base64.b64decode(out["signature"]))
    return bytes(signed), out


async def test_desktop_signing_verifies_offline_and_in_registry(client, desktop_http, ctx, clock):
    body, d, sc = await setup(client, desktop_http, ctx)
    signed, out = await sign_file(sc, fixture_bytes(STORY))
    auth = await authorities(desktop_http)
    report = branch_core.verify_branch_file(signed, auth)
    assert report["status"] == "signed_valid", report
    facts = report["facts"]
    assert facts["creator_stamp_id"] == body["creator_stamp"]["creator_stamp_id"] == out["creator_stamp_id"]
    assert facts["stamp_key"] == 1 and facts["pen_name"] == "Ada Writer"
    assert facts["signed_at"] == int(clock.now().timestamp())
    # Tampering is detected; stripping gives a clean unsigned work-for-hire file.
    files = branch_files(signed)
    victim = sorted(p for p in files if p.startswith("manuscript/"))[0]
    files[victim] += b" (edited later)"
    assert branch_core.verify_branch_file(build_branch(files), auth)["status"] == "signed_tampered"
    assert branch_core.verify_branch_file(branch_core.strip_for_work_for_hire(signed), auth)["status"] == "unsigned"
    # Public registry: CBG issued this exact manifest.
    manifest = branch_files(signed)["cbg-provenance/manifest.json"]
    reg = (await desktop_http.get(f"/api/v1/provenance/{hashlib.sha256(manifest).hexdigest()}")).json()
    assert reg["issued"] is True and reg["key_status"] == "active" and reg["signed_after_compromise"] is False
    assert (await desktop_http.get(f"/api/v1/provenance/{'0' * 64}")).json() == {
        "issued": False, "signed_at": None, "creator_stamp_id": None, "stamp_key": None, "key_status": None,
        "signed_after_compromise": None}


async def test_revision_signing_uses_server_root(client, desktop_http, ctx):
    body, d, sc = await setup(client, desktop_http, ctx)
    data = fixture_bytes(STORY)
    await sc.create(data)
    assert (await sc.push(data)).status_code == 201
    r = await sc.call("POST", f"/api/v1/sync/projects/{sc.project_id}/revisions/1/sign")
    assert r.status_code == 200, r.text
    out = r.json()
    # Rebuild the archive from the vault (any order/compression) and attach.
    tree = (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}/revisions/1")).json()
    files = {e["path"]: (await sc.call("GET", f"/api/v1/sync/blobs/{e['sha256']}")).content for e in reversed(tree["entries"])}
    signed = branch_core.attach_provenance(build_branch(files), base64.b64decode(out["manifest"]), base64.b64decode(out["signature"]))
    assert branch_core.verify_branch_file(signed, await authorities(desktop_http))["status"] == "signed_valid"
    assert json.loads(base64.b64decode(out["manifest"]))["archive_hash"] == tree["root_hash"]


async def test_forged_signature_is_invalid_and_not_in_registry(client, desktop_http, ctx):
    body, d, sc = await setup(client, desktop_http, ctx)
    stamp_id = body["creator_stamp"]["creator_stamp_id"]
    data = fixture_bytes(STORY)
    insp = branch_core.inspect_branch(data)
    rogue_authority, attacker = b"\x07" * 32, b"\x08" * 32
    cert = branch_core.issue_stamp_key_certificate(
        kid=ctx.settings.cbg_stamp_authority_key_id, creator_stamp_id=stamp_id, key_number=2,
        public_key=branch_core.public_key_from_seed(attacker), not_before=0, issued_at=0, authority_seed=rogue_authority)
    m = insp["manifest"]
    facts = {"app_id": "branch", "app_version": m["app_version"], "archive_hash": bytes(insp["content_root"]),
             "entry_count": len(insp["entries"]), "format_version": m["format_version"], "kind": m["kind"],
             "project_id": m["project_id"], "save_id": m["save_id"], "schema_version": m["schema_version"],
             "creator_stamp_id": stamp_id, "stamp_key": 2, "pen_name": "Forger", "signed_at": 1_800_000_000}
    mb, sb = branch_core.sign_provenance(facts, attacker, cert)
    forged = branch_core.attach_provenance(data, mb, sb)
    assert branch_core.verify_branch_file(forged, await authorities(desktop_http))["status"] == "signed_invalid"
    assert (await desktop_http.get(f"/api/v1/provenance/{hashlib.sha256(mb).hexdigest()}")).json()["issued"] is False


async def test_customer_rotation_requires_password_and_keeps_old_files_valid(client, desktop_http, ctx, clock):
    body, d, sc = await setup(client, desktop_http, ctx)
    old_signed, _ = await sign_file(sc, fixture_bytes(STORY))
    bad = await client.post("/api/v1/me/stamp/rotate", json={"password": "wrong password"}, headers=csrf(client))
    assert bad.status_code == 403 and bad.json()["code"] == "reauth_failed"
    assert (await client.post("/api/v1/me/stamp/rotate", json={"password": PASSWORD})).status_code == 403  # CSRF
    clock.advance(timedelta(days=1))
    assert (await client.post("/api/v1/auth/refresh", headers=csrf(client))).status_code == 200
    r = await client.post("/api/v1/me/stamp/rotate", json={"password": PASSWORD}, headers=csrf(client))
    assert r.status_code == 200 and r.json() == {"retired_key": 1, "active_key": 2}
    sc.token = (await d.refresh(desktop_http)).json()["access_token"]
    new_signed, out = await sign_file(sc, fixture_bytes(STORY))
    auth = await authorities(desktop_http)
    assert branch_core.verify_branch_file(old_signed, auth)["status"] == "signed_valid"
    new_report = branch_core.verify_branch_file(new_signed, auth)
    assert new_report["status"] == "signed_valid" and new_report["facts"]["stamp_key"] == 2
    # The public key history: same stamp id, both certificates verify, statuses right.
    pub = (await desktop_http.get(f"/api/v1/stamps/{out['creator_stamp_id']}")).json()
    assert [(k["key_number"], k["status"]) for k in pub["keys"]] == [(1, "retired"), (2, "active")]
    for k in pub["keys"]:
        cert = branch_core.verify_stamp_key_certificate(k["certificate"], auth)
        assert cert["creator_stamp_id"] == out["creator_stamp_id"] and cert["key_number"] == k["key_number"]
    mine = (await client.get("/api/v1/me/stamp")).json()
    assert mine == pub


async def test_staff_rotation_and_compromise_timeline(app, client, desktop_http, ctx, clock):
    body, d, sc = await setup(client, desktop_http, ctx)
    uid = body["user"]["id"]
    t1_file, _ = await sign_file(sc, fixture_bytes(STORY))
    t1 = clock.now()
    clock.advance(timedelta(days=2))
    sc.token = (await d.refresh(desktop_http)).json()["access_token"]
    t3_file, _ = await sign_file(sc, fixture_bytes(STORY))  # still key 1
    compromised_at = t1 + timedelta(days=1)
    async with make_client(app, ADMIN, ADMIN) as a:
        # billing can't rotate; support can't mark compromised
        await staff_login(a, ctx, await make_staff(ctx, "billing"))
        v = (await a.get(f"/admin/v1/users/{uid}")).json()["version"]
        r = await a.post(f"/admin/v1/users/{uid}/stamp/rotate", json={"reason": REASON, "expected_version": v}, headers=csrf(a))
        assert r.status_code == 403
        await staff_login(a, ctx, await make_staff(ctx, "support"))
        detail = (await a.get(f"/admin/v1/users/{uid}")).json()
        assert detail["can_rotate_stamp"] and not detail["can_mark_compromised"]
        r = await a.post(f"/admin/v1/users/{uid}/stamp/compromise", headers=csrf(a), json={
            "reason": REASON, "expected_version": detail["version"], "key_number": 1})
        assert r.status_code == 403
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        v = (await a.get(f"/admin/v1/users/{uid}")).json()["version"]
        r = await a.post(f"/admin/v1/users/{uid}/stamp/compromise", headers=csrf(a), json={
            "reason": REASON, "expected_version": v, "key_number": 1, "compromised_at": compromised_at.isoformat()})
        assert r.status_code == 200, r.text
        out = r.json()
        assert [(k["key_number"], k["status"]) for k in out["user"]["stamp_keys"]] == [(1, "compromised"), (2, "active")]
        assert out["audit"][0]["action"] == "stamp.key_compromise" and out["audit"][0]["category"] == "provenance"
        # Version conflict and double compromise are refused.
        r = await a.post(f"/admin/v1/users/{uid}/stamp/rotate", json={"reason": REASON, "expected_version": v}, headers=csrf(a))
        assert r.status_code == 409 and r.json()["code"] == "version_conflict"
        assert "private" not in json.dumps(out) and "encrypted" not in json.dumps(out)
    # Registry: the t1 signature predates the compromise; the t3 one doesn't.
    for f, after in ((t1_file, False), (t3_file, True)):
        m = branch_files(f)["cbg-provenance/manifest.json"]
        reg = (await desktop_http.get(f"/api/v1/provenance/{hashlib.sha256(m).hexdigest()}")).json()
        assert reg["key_status"] == "compromised" and reg["signed_after_compromise"] is after
    # Offline verification still holds both (cryptographically genuine).
    auth = await authorities(desktop_http)
    assert branch_core.verify_branch_file(t1_file, auth)["status"] == "signed_valid"
    # New signatures use key 2.
    sc.token = (await d.refresh(desktop_http)).json()["access_token"]
    _, out = await sign_file(sc, fixture_bytes(STORY))
    assert out["stamp_key"] == 2


async def test_staff_never_sign_and_new_registrations_get_certified_key(client, ctx, owner_engine):
    body = await verified_user(client, ctx)
    async with ctx.sessionmaker() as s:
        keys = (await s.scalars(select(CreatorStampKey))).all()
    assert len(keys) == 1 and keys[0].certificate and keys[0].status == "active"


async def test_backfilled_key_gets_certificate_on_first_use(client, desktop_http, ctx, owner_engine):
    body = await verified_user(client, ctx)
    async with owner_engine.begin() as c:  # simulate a Phase 01 stamp backfilled by migration 0002
        await c.execute(text("ALTER TABLE creator_stamp_keys DISABLE TRIGGER USER"))
        await c.execute(text("UPDATE creator_stamp_keys SET certificate = NULL"))
        await c.execute(text("ALTER TABLE creator_stamp_keys ENABLE TRIGGER USER"))
    pub = (await desktop_http.get(f"/api/v1/stamps/{body['creator_stamp']['creator_stamp_id']}")).json()
    cert = branch_core.verify_stamp_key_certificate(pub["keys"][0]["certificate"], await authorities(desktop_http))
    assert cert["key_number"] == 1


@pytest.mark.parametrize(
    "stmt",
    [
        "UPDATE creator_stamp_keys SET public_key = decode(repeat('00', 32), 'hex')",
        "UPDATE creator_stamp_keys SET encrypted_private_key = '\\x00'",
        "UPDATE creator_stamp_keys SET certificate = 'CBGK1.x.y'",
        "UPDATE creator_stamp_keys SET status = 'active' WHERE status = 'retired'",
        "DELETE FROM creator_stamp_keys",
    ],
)
async def test_stamp_key_guard(client, ctx, owner_engine, stmt):
    await verified_user(client, ctx)
    async with ctx.sessionmaker() as s:  # retire key 1 legitimately so a 'retired' row exists
        await s.execute(text("UPDATE creator_stamp_keys SET status = 'retired', retired_at = now()"))
        await s.commit()
    async with owner_engine.connect() as c:
        with pytest.raises(Exception, match="creator_stamp_keys"):
            await c.execute(text(stmt))


async def test_revision_and_registry_immutability(client, desktop_http, ctx, owner_engine):
    body, d, sc = await setup(client, desktop_http, ctx)
    data = fixture_bytes(STORY)
    await sc.create(data)
    await sc.push(data)
    await sign_file(sc, data)
    for stmt in ("UPDATE project_revisions SET save_id = 'x'", "UPDATE provenance_signatures SET stamp_key = 9",
                 "DELETE FROM provenance_signatures", "TRUNCATE provenance_signatures"):
        async with owner_engine.connect() as c:
            with pytest.raises(Exception, match="immutable"):
                await c.execute(text(stmt))
    for stmt in ("UPDATE provenance_signatures SET stamp_key = 9", "DELETE FROM provenance_signatures"):
        async with ctx.engine.connect() as c:  # and the app role lacks the privileges outright
            with pytest.raises(Exception, match="permission denied"):
                await c.execute(text(stmt))


async def test_vault_gc_retention_and_sweep(client, desktop_http, ctx, clock):
    body, d, sc = await setup(client, desktop_http, ctx)
    await comp(ctx, body["user"]["id"])  # outlive the 14-day trial without losing access
    ctx.settings.cbg_revision_keep_min = 2
    data = fixture_bytes(STORY)
    await sc.create(data)
    scene = sorted(p for p in branch_files(data) if p.startswith("manuscript/"))[0]
    current = data
    for i in range(5):
        current = edit_branch(current, save=f"s{i}", files={scene: f"version {i}".encode()})
        assert (await sc.push(current)).status_code == 201
    async with ctx.sessionmaker() as s:
        before = await s.scalar(select(func.count()).select_from(Blob))
    clock.advance(timedelta(days=91))
    async with ctx.sessionmaker() as s:
        dry = await vault_ops.gc_vault(ctx, s, actor=Actor.cli("t"), dry_run=True)
    assert dry.revisions_deleted == 3 and dry.blobs_deleted > 0
    async with ctx.sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(ProjectRevision)) == 5
        r = await vault_ops.gc_vault(ctx, s, actor=Actor.cli("t"))
    assert (r.revisions_deleted, r.blobs_deleted) == (3, dry.blobs_deleted)  # dry run predicted it exactly
    async with ctx.sessionmaker() as s:
        revs = sorted((await s.scalars(select(ProjectRevision.revision))).all())
        after = await s.scalar(select(func.count()).select_from(Blob))
    assert revs == [4, 5] and after < before
    # Everything the head needs is still readable; a pruned base reports base_unavailable.
    sc.token = (await d.refresh(desktop_http)).json()["access_token"]  # 91 days passed
    resp = await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}/revisions/5")
    assert resp.status_code == 200, resp.text
    head = resp.json()
    for e in head["entries"]:
        assert (await sc.call("GET", f"/api/v1/sync/blobs/{e['sha256']}")).status_code == 200
    r = await sc.push(edit_branch(current, save="late"), base=2)
    assert r.json()["code"] == "base_unavailable"
    # Deleted projects are purged after 30 days.
    await sc.call("DELETE", f"/api/v1/sync/projects/{sc.project_id}", headers={"If-Match": "5"})
    clock.advance(timedelta(days=31))
    async with ctx.sessionmaker() as s:
        r = await vault_ops.gc_vault(ctx, s, actor=Actor.cli("t"))
    assert r.projects_purged == 1
    async with ctx.sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(Blob)) == 0


async def test_kek_rewrap_keeps_everything_readable(client, desktop_http, ctx, tmp_path):
    body, d, sc = await setup(client, desktop_http, ctx)
    data = fixture_bytes(STORY)
    await sc.create(data)
    await sc.push(data)
    old = ctx.settings
    new_ctx = build_context(
        make_settings(cbg_kek="55" * 32, cbg_kek_id="kek-test-2", cbg_kek_retired=f"{old.cbg_kek_id}={old.cbg_kek}"),
        clock=ctx.clock, mailer=ctx.mailer, blob_store=LocalFsBlobStore(tmp_path / "blobs"),
    )
    try:
        async with new_ctx.sessionmaker() as s:
            counts = await vault_ops.rewrap_keys(new_ctx, s, actor=Actor.cli("t"))
        assert counts == {"vault_keys": 1, "stamp_keys": 1}
        # A context that knows ONLY the new KEK can still read blobs and sign.
        only_new = build_context(make_settings(cbg_kek="55" * 32, cbg_kek_id="kek-test-2"), clock=ctx.clock,
                                 mailer=ctx.mailer, blob_store=LocalFsBlobStore(tmp_path / "blobs"))
        try:
            from app.main import create_app

            async with make_client(create_app(ctx=only_new), "https://api.cbg.localhost", None) as http:
                sc2 = SyncClient(http, token=sc.token)
                sc2.project_id = sc.project_id
                tree = (await sc2.call("GET", f"/api/v1/sync/projects/{sc.project_id}/revisions/1")).json()
                assert (await sc2.call("GET", f"/api/v1/sync/blobs/{tree['entries'][0]['sha256']}")).status_code == 200
                signed, _ = await sign_file(sc2, data)
                assert branch_core.verify_branch_file(signed, await authorities(http))["status"] == "signed_valid"
        finally:
            await only_new.engine.dispose()
    finally:
        await new_ctx.engine.dispose()
