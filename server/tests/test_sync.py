"""Phase 02 sync vault: quota (incl. concurrency), per-user dedup, encryption
at rest, deterministic conflict detection, entitlement gating."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import timedelta

import branch_core
import jwt
import pytest
from sqlalchemy import func, select, text

from app.db.models import Blob, Project, ProjectRecord
from app.services import admin, vault
from app.services.audit import Actor, RequestMeta
from tests.conftest import ADMIN, API, make_client
from tests.helpers import (
    Desktop,
    SyncClient,
    branch_files,
    csrf,
    edit_branch,
    fixture_bytes,
    get_user,
    make_staff,
    staff_login,
    verified_user,
)

STORY8 = "story-schema8.branch"
STORY11 = "story-schema11.branch"
UNIVERSE = "universe-v2.branch"
STAFF = Actor(None, "cli:pytest", "super_admin")
REASON = "pytest staff action reason"
SENTINEL = "ZEBRA-SENTINEL-PROSE-7731"


async def device(client, desktop_http, ctx):  # noqa: ANN001, ANN201
    body = await verified_user(client, ctx)
    d = Desktop()
    assert (await d.link(client, desktop_http)).status_code == 200
    return body["user"]["id"], d


async def synced(client, desktop_http, ctx, name=STORY8):  # noqa: ANN001, ANN201
    uid, d = await device(client, desktop_http, ctx)
    sc = SyncClient(desktop_http, token=d.access_token)
    data = fixture_bytes(name)
    assert (await sc.create(data)).status_code == 201
    r = await sc.push(data)
    assert r.status_code == 201, r.text
    return uid, d, sc, data


def scene(data: bytes) -> str:
    return sorted(p for p in branch_files(data) if p.startswith("manuscript/"))[0]


def scenes(data: bytes) -> list[str]:
    return sorted(p for p in branch_files(data) if p.startswith("manuscript/"))


# ------------------------------------------------------------------ push ----


async def test_create_push_pull_round_trip(client, desktop_http, ctx):
    _, _, sc, data = await synced(client, desktop_http, ctx, STORY11)
    proj = (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}")).json()
    insp = branch_core.inspect_branch(data)
    assert proj["head_revision"] == 1 and proj["title"] == "My Novel"
    assert proj["head_root"] == bytes(insp["content_root"]).hex()
    assert proj["project_key"] == insp["manifest"]["project_id"] and proj["schema_version"] == 11
    tree = (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}/revisions/1")).json()
    assert len(tree["records"]) == len(insp["records"])  # server derived the same fingerprints
    assert {r["key"]: r["fingerprint"] for r in tree["records"]} == {
        r["key"]: bytes(r["fingerprint"]).hex() for r in insp["records"]
    }
    # Pull every file back and rebuild an identical content root.
    files = {}
    for e in tree["entries"]:
        r = await sc.call("GET", f"/api/v1/sync/blobs/{e['sha256']}")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        files[e["path"]] = r.content
    assert branch_files(data) == files
    changes = (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}/changes", params={"since": 0})).json()
    assert len(changes["changes"]) == len(tree["entries"]) + len(tree["records"])


async def test_commit_validation(client, desktop_http, ctx):
    _, _, sc, data = await synced(client, desktop_http, ctx)
    insp = branch_core.inspect_branch(data)
    entries = [{"path": e["path"], "sha256": bytes(e["sha256"]).hex(), "size": e["size"]} for e in insp["entries"]]
    root = bytes(insp["content_root"]).hex()
    url = f"/api/v1/sync/projects/{sc.project_id}/revisions"
    base = {"base_revision": 1, "idempotency_key": str(uuid.uuid4())}
    r = await sc.call("POST", url, json={**base, "root_hash": "0" * 64, "entries": entries})
    assert r.json()["code"] == "root_mismatch"
    ghost = entries + [{"path": "manuscript/ghost.txt", "sha256": "ab" * 32, "size": 3}]
    ghost_root = bytes(branch_core.archive_hash_from_digests([(e["path"], bytes.fromhex(e["sha256"])) for e in ghost])).hex()
    r = await sc.call("POST", url, json={**base, "root_hash": ghost_root, "entries": ghost})
    assert r.json()["code"] == "missing_blobs" and r.json()["missing"] == ["ab" * 32]
    bad = [{**entries[0], "path": "../evil"}] + entries[1:]
    r = await sc.call("POST", url, json={**base, "root_hash": root, "entries": bad})
    assert r.status_code == 422
    prov = entries + [{**entries[0], "path": "cbg-provenance/manifest.json"}]
    r = await sc.call("POST", url, json={**base, "root_hash": root, "entries": prov})
    assert r.status_code == 422
    # Another project's snapshot can't be pushed into this one.
    other = fixture_bytes(STORY11)
    await sc.upload(other)
    oi = branch_core.inspect_branch(other)
    r = await sc.call("POST", url, json={**base, "root_hash": bytes(oi["content_root"]).hex(), "entries": [
        {"path": e["path"], "sha256": bytes(e["sha256"]).hex(), "size": e["size"]} for e in oi["entries"]]})
    assert r.json()["code"] == "manifest_mismatch"


async def test_idempotent_retry_replays(client, desktop_http, ctx):
    _, _, sc, data = await synced(client, desktop_http, ctx)
    edited = edit_branch(data, files={scene(data): b"Edited once."})
    key = uuid.uuid4()
    first = await sc.push(edited, base=1, key=key)
    again = await sc.push(edited, base=1, key=key)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == {**first.json(), "replayed": True}


# ------------------------------------------------------------------ quota ---


async def test_story_quota_universe_counts_and_delete_frees(client, desktop_http, ctx):
    uid, d = await device(client, desktop_http, ctx)
    sc = SyncClient(desktop_http, token=d.access_token)
    universe = fixture_bytes(UNIVERSE)
    assert (await sc.create(universe)).status_code == 201  # 2 stories
    story = fixture_bytes(STORY8)
    s2 = SyncClient(desktop_http, token=d.access_token)
    assert (await s2.create(story)).status_code == 201  # 3 of 3
    s3 = SyncClient(desktop_http, token=d.access_token)
    r = await s3.create(fixture_bytes(STORY11))
    assert r.status_code == 409 and r.json()["code"] == "quota_exceeded" and r.json()["stories_used"] == 3
    quota = (await sc.call("GET", "/api/v1/sync/quota")).json()
    assert (quota["stories_used"], quota["story_cloud_quota"]) == (3, 3)
    # Creating again is idempotent (no double count).
    assert (await s2.create(story)).status_code == 200
    # Delete frees the slot (If-Match guards against deleting newer work).
    stale = await s2.call("DELETE", f"/api/v1/sync/projects/{s2.project_id}", headers={"If-Match": "5"})
    assert stale.status_code == 409
    assert (await s2.call("DELETE", f"/api/v1/sync/projects/{s2.project_id}", headers={"If-Match": "0"})).status_code == 204
    assert (await s3.create(fixture_bytes(STORY11))).status_code == 201


async def test_universe_commit_derives_story_count_and_rechecks_quota(client, desktop_http, ctx):
    uid, d = await device(client, desktop_http, ctx)
    sc = SyncClient(desktop_http, token=d.access_token)
    universe = fixture_bytes(UNIVERSE)
    r = await sc.call("POST", "/api/v1/sync/projects", json={
        "project_key": branch_core.inspect_branch(universe)["manifest"]["project_id"], "kind": "universe",
        "title": "Cycle", "story_count": 1})
    sc.project_id, sc.base = r.json()["id"], 0
    filler = SyncClient(desktop_http, token=d.access_token)
    await filler.create(fixture_bytes(STORY8))
    await SyncClient(desktop_http, token=d.access_token).create(fixture_bytes(STORY11))  # 3 of 3 reserved
    r = await sc.push(universe)  # the server counts 2 stories in the bundle -> over quota
    assert r.status_code == 409 and r.json()["code"] == "quota_exceeded"
    await filler.call("DELETE", f"/api/v1/sync/projects/{filler.project_id}", headers={"If-Match": "0"})
    assert (await sc.push(universe)).status_code == 201
    assert (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}")).json()["story_count"] == 2


async def test_concurrent_creates_for_last_slot_exactly_one_wins(client, desktop_http, ctx):
    uid, d = await device(client, desktop_http, ctx)
    await SyncClient(desktop_http, token=d.access_token).create(fixture_bytes(UNIVERSE))  # 2 of 3
    keys = [f"story_race_{i}" for i in range(6)]
    sc = SyncClient(desktop_http, token=d.access_token)
    results = await asyncio.gather(*(sc.call("POST", "/api/v1/sync/projects", json={
        "project_key": k, "kind": "story", "title": k, "story_count": 1}) for k in keys))
    assert sorted(r.status_code for r in results) == [201, 409, 409, 409, 409, 409]
    async with ctx.sessionmaker() as s:
        used = await s.scalar(select(func.sum(Project.story_count)).where(Project.status == "active"))
    assert used == 3


async def test_lowering_quota_blocks_new_projects_only(client, desktop_http, ctx):
    uid, d, sc, data = await synced(client, desktop_http, ctx)
    u = await get_user(ctx, uid)
    async with ctx.sessionmaker() as s:
        await admin.update_entitlements(ctx, s, STAFF, user_id=u.id, changes={"story_cloud_quota": 0}, reason=REASON,
                                        expected_version=u.version, meta=RequestMeta())
    assert (await sc.push(edit_branch(data, files={scene(data): b"still syncing"}))).status_code == 201
    r = await SyncClient(desktop_http, token=d.access_token).create(fixture_bytes(STORY11))
    assert r.json()["code"] == "quota_exceeded"


# ---------------------------------------------------- dedup & isolation ----


async def test_dedup_and_no_cross_user_visibility(app, client, desktop_http, ctx):
    uid, d, sc, data = await synced(client, desktop_http, ctx)
    # A second push of unchanged content uploads nothing.
    assert await sc.upload(data) == []
    edited = edit_branch(data, files={scene(data): b"Only this changed."})
    assert len(await sc.upload(edited)) == 2  # the edited scene + Branch's rewritten manifest.json
    # Identical content at two paths is stored once.
    dup = edit_branch(data, files={"manuscript/copy.txt": branch_files(data)[scene(data)]})
    await sc.upload(dup)
    async with ctx.sessionmaker() as s:
        rows = await s.scalar(select(func.count()).select_from(Blob).where(
            Blob.content_hash == hashlib.sha256(branch_files(data)[scene(data)]).digest()))
    assert rows == 1
    # Another user holding identical content learns nothing: it's "missing" for them,
    # and uploading creates their own, separately encrypted object.
    async with make_client(app, API, "https://cbg.localhost") as other_web:
        _, d2 = await device(other_web, desktop_http, ctx)
    other = SyncClient(desktop_http, token=d2.access_token)
    hashes = [bytes(e["sha256"]).hex() for e in branch_core.inspect_branch(data)["entries"]]
    r = await other.call("POST", "/api/v1/sync/blobs/missing", json={"hashes": hashes})
    assert sorted(r.json()["missing"]) == sorted(set(hashes))
    assert (await other.call("GET", f"/api/v1/sync/blobs/{hashes[0]}")).status_code == 404
    await other.upload(data)
    async with ctx.sessionmaker() as s:
        keys = (await s.scalars(select(Blob.object_key).where(Blob.content_hash == bytes.fromhex(hashes[0])))).all()
    assert len(keys) == 2 and keys[0] != keys[1]


async def test_upload_hash_mismatch_and_caps(client, desktop_http, ctx):
    uid, d = await device(client, desktop_http, ctx)
    sc = SyncClient(desktop_http, token=d.access_token)
    r = await sc.call("PUT", f"/api/v1/sync/blobs/{'00' * 32}", content=b"not that")
    assert r.status_code == 422 and r.json()["code"] == "hash_mismatch"
    ctx.settings.cbg_vault_max_blob_bytes = 8
    big = b"x" * 9
    r = await sc.call("PUT", f"/api/v1/sync/blobs/{hashlib.sha256(big).hexdigest()}", content=big)
    assert r.status_code == 413 and r.json()["code"] == "storage_cap_reached"
    ctx.settings.cbg_vault_max_blob_bytes = 64 << 20
    ctx.settings.cbg_vault_max_user_bytes = 10
    small = b"0123456789A"
    r = await sc.call("PUT", f"/api/v1/sync/blobs/{hashlib.sha256(small).hexdigest()}", content=small)
    assert r.status_code == 409 and r.json()["code"] == "storage_cap_reached"


async def test_encryption_at_rest_no_plaintext_anywhere(app, client, desktop_http, ctx, owner_engine, caplog, tmp_path):
    caplog.set_level("DEBUG")
    uid, d = await device(client, desktop_http, ctx)
    sc = SyncClient(desktop_http, token=d.access_token)
    data = edit_branch(fixture_bytes(STORY11), files={scene(fixture_bytes(STORY11)): f"The {SENTINEL} spoke.".encode()})
    await sc.create(data, title=f"Title {SENTINEL}")
    assert (await sc.push(data)).status_code == 201
    # Object store: ciphertext only.
    for f in (tmp_path / "blobs").rglob("*"):
        if f.is_file():
            raw = f.read_bytes()
            assert SENTINEL.encode() not in raw and b"Mara" not in raw and raw[:5] == b"CBGB1"
    # Database: no plaintext in any column of any table.
    async with owner_engine.connect() as c:
        tables = (await c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'"))).scalars().all()
        for t in tables:
            dump = (await c.execute(text(f"SELECT coalesce(string_agg(t::text, ''), '') FROM {t} t"))).scalar()
            assert SENTINEL not in dump and SENTINEL.encode().hex() not in dump, t
    # Logs and the staff view.
    assert SENTINEL not in caplog.text
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        detail = (await a.get(f"/admin/v1/users/{uid}")).json()
    assert SENTINEL not in json.dumps(detail) and "manuscript/" not in json.dumps(detail)
    assert detail["vault"]["projects"] == 1 and detail["vault"]["stories_used"] == 1
    assert detail["vault"]["bytes_used"] > 0 and detail["vault"]["revisions"] == 1
    # The owner, and only the owner, gets the plaintext back.
    tree = (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}/revisions/1")).json()
    h = next(e["sha256"] for e in tree["entries"] if e["path"] == scene(data))
    assert SENTINEL.encode() in (await sc.call("GET", f"/api/v1/sync/blobs/{h}")).content


async def test_blob_bound_to_user_and_hash(client, desktop_http, ctx):
    uid, _d, _sc, data = await synced(client, desktop_http, ctx)
    async with ctx.sessionmaker() as s:
        b = (await s.scalars(select(Blob).where(Blob.user_id == uuid.UUID(uid)))).first()
        key_id, dek = await vault.vault_key(ctx, s, uuid.UUID(uid))
    sealed = await ctx.blob_store.get(b.object_key)
    assert vault.open_sealed(dek, uuid.UUID(uid), b.content_hash, sealed)
    with pytest.raises(Exception):
        vault.open_sealed(dek, uuid.uuid4(), b.content_hash, sealed)  # moved to another user
    with pytest.raises(Exception):
        vault.open_sealed(dek, uuid.UUID(uid), b"\x00" * 32, sealed)  # relabelled hash
    with pytest.raises(Exception):
        vault.open_sealed(b"\x01" * 32, uuid.UUID(uid), b.content_hash, sealed)  # another user's key


# -------------------------------------------------------------- conflicts ---


async def test_conflict_matrix(client, desktop_http, ctx):
    uid, d, sc, data = await synced(client, desktop_http, ctx)
    s1, s2 = scenes(data)[:2]
    laptop = SyncClient(desktop_http, token=d.access_token)
    laptop.project_id, laptop.base = sc.project_id, 1
    # Disjoint edits from the same base: first wins, second is stale_base (nothing written).
    assert (await sc.push(edit_branch(data, save="a", files={s1: b"A"}))).status_code == 201
    r = await laptop.push(edit_branch(data, save="b", files={s2: b"B"}))
    assert r.status_code == 409 and r.json()["code"] == "stale_base"
    assert any(c["key"] == f"file:{s1}" for c in r.json()["theirs"])
    assert r.json()["head_revision"] == 2
    # Same scene edited differently -> conflict naming exactly that file.
    r = await laptop.push(edit_branch(data, save="c", files={s1: b"C"}))
    assert r.json()["code"] == "conflict"
    assert [c["key"] for c in r.json()["conflicts"]] == [f"file:{s1}"]
    # Identical change on both sides is not a conflict (still must rebase).
    assert (await laptop.push(edit_branch(data, save="d", files={s1: b"A"}))).json()["code"] == "stale_base"
    # Delete vs edit.
    assert (await laptop.push(edit_branch(data, save="e", files={s1: None}))).json()["code"] == "conflict"
    # Rebase: base = head 2, then the push lands.
    laptop.base = 2
    rebased = edit_branch(edit_branch(data, save="a", files={s1: b"A"}), save="f", files={s2: b"B"})
    assert (await laptop.push(rebased)).status_code == 201
    assert (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}")).json()["head_revision"] == 3


async def test_record_level_conflicts(client, desktop_http, ctx):
    uid, d, sc, data = await synced(client, desktop_http, ctx)
    story = json.loads(branch_files(data)["data/story.json"])
    chars = list(story["tables"]["characters"])
    c1, c2 = chars[0], chars[1]
    other = SyncClient(desktop_http, token=d.access_token)
    other.project_id, other.base = sc.project_id, 1
    assert (await sc.push(edit_branch(data, record=("data/story.json", "characters", c1, {"motivation": "x"})))).status_code == 201
    # Different record in the same table file: disjoint.
    r = await other.push(edit_branch(data, save="o1", record=("data/story.json", "characters", c2, {"motivation": "y"})))
    assert r.json()["code"] == "stale_base"
    # Same record: conflict on record key (table files never conflict as whole files).
    r = await other.push(edit_branch(data, save="o2", record=("data/story.json", "characters", c1, {"motivation": "z"})))
    assert r.json()["code"] == "conflict"
    assert [c["key"] for c in r.json()["conflicts"]] == [f"record:data/story.json#characters/{c1}"]
    async with ctx.sessionmaker() as s:
        updated = dict((await s.execute(select(ProjectRecord.record_key, ProjectRecord.updated_revision).where(
            ProjectRecord.table_name == "characters"))).all())
    assert updated[c1] == 2 and updated[c2] == 1


async def test_two_devices_racing_from_same_base_exactly_one_commits(client, desktop_http, ctx):
    uid, d, sc, data = await synced(client, desktop_http, ctx)
    s1, s2 = scenes(data)[:2]
    clients = []
    for i in range(5):
        c = SyncClient(desktop_http, token=d.access_token)
        c.project_id, c.base = sc.project_id, 1
        clients.append(c)
    versions = [edit_branch(data, save=f"r{i}", files={s1 if i % 2 else s2: f"race {i}".encode()}) for i in range(5)]
    for c, v in zip(clients, versions, strict=True):
        await c.upload(v)
    results = await asyncio.gather(*(c.push(v) for c, v in zip(clients, versions, strict=True)))
    codes = sorted(r.status_code for r in results)
    assert codes == [201, 409, 409, 409, 409]
    assert (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}")).json()["head_revision"] == 2


async def test_offline_edit_then_reconnect(client, desktop_http, ctx):
    """Desktop edits offline from rev 1 while the web pushes revs 2 and 3."""
    uid, d, desktop, data = await synced(client, desktop_http, ctx)
    s1, s2, s3 = scenes(data)[:3]
    web = SyncClient(client)
    web.project_id, web.base = desktop.project_id, 1
    v2 = edit_branch(data, save="w2", files={s2: b"web two"})
    v3 = edit_branch(v2, save="w3", files={s3: b"web three"})
    assert (await web.push(v2)).status_code == 201
    assert (await web.push(v3)).status_code == 201
    offline = edit_branch(data, save="off", files={s1: b"written on the train"})
    r = await desktop.push(offline)
    assert r.json()["code"] == "stale_base" and r.json()["head_revision"] == 3
    theirs = {c["key"] for c in r.json()["theirs"]}
    assert {f"file:{s2}", f"file:{s3}"} <= theirs
    # Branch merges (disjoint) and pushes on top of 3.
    desktop.base = 3
    merged = edit_branch(v3, save="merged", files={s1: b"written on the train"})
    assert (await desktop.push(merged)).status_code == 201


# ------------------------------------------------------------ enforcement ---


@pytest.mark.parametrize(
    ("state", "read", "write", "code"),
    [
        ("entitled", 200, 201, None),
        ("pause", 200, 403, "paused"),
        ("canceled", 200, 403, "paused"),
        # Freeze/lock-out bump session_epoch: the sync token dies at once (401) and the
        # desktop's next license refresh returns the signed denial.
        ("freeze", 401, 401, "frozen"),
        ("lockout", 401, 401, "locked_out"),
        ("revoke", 403, 403, "device_revoked"),
        ("app_disabled", 403, 403, "app_disabled"),
    ],
)
async def test_entitlement_gate(app, client, desktop_http, ctx, owner_engine, state, read, write, code):
    uid, d, sc, data = await synced(client, desktop_http, ctx)
    u = await get_user(ctx, uid)
    async with ctx.sessionmaker() as s:
        if state in ("pause", "freeze", "lockout"):
            await admin.change_status(ctx, s, STAFF, user_id=u.id, action=state, reason=REASON,
                                      expected_version=u.version, meta=RequestMeta())
        elif state == "canceled":
            await admin.update_entitlements(ctx, s, STAFF, user_id=u.id, changes={"subscription_status": "canceled"},
                                            reason=REASON, expected_version=u.version, meta=RequestMeta())
        elif state == "revoke":
            async with make_client(app, ADMIN, ADMIN) as a:
                await staff_login(a, ctx, await make_staff(ctx, "support"))
                detail = (await a.get(f"/admin/v1/users/{uid}")).json()
                r = await a.post(f"/admin/v1/users/{uid}/devices/{detail['devices'][0]['id']}/revoke",
                                 json={"reason": REASON, "expected_version": detail["version"]}, headers=csrf(a))
                assert r.status_code == 200
        elif state == "app_disabled":
            async with owner_engine.begin() as c:
                await c.execute(text("UPDATE app_registry SET status='disabled' WHERE app_id='branch'"))
    r = await sc.call("GET", "/api/v1/sync/projects")
    assert r.status_code == read, r.text
    if read == 403:
        assert r.json()["code"] == code
    elif read == 200:
        tree = (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}/revisions/1")).json()
        assert (await sc.call("GET", f"/api/v1/sync/blobs/{tree['entries'][0]['sha256']}")).status_code == 200
    if write == 201:
        assert (await sc.push(edit_branch(data, files={scene(data): b"new"}))).status_code == 201
    else:
        for method, url, body in (
            ("POST", "/api/v1/sync/blobs/missing", {"hashes": []}),
            ("POST", f"/api/v1/sync/projects/{sc.project_id}/revisions",
             {"base_revision": 1, "idempotency_key": str(uuid.uuid4()), "root_hash": "0" * 64,
              "entries": [{"path": "manifest.json", "sha256": "0" * 64, "size": 1}]}),
            ("POST", "/api/v1/sync/projects", {"project_key": "k", "kind": "story", "title": "t"}),
            ("POST", f"/api/v1/sync/projects/{sc.project_id}/revisions/1/sign", None),
        ):
            w = await sc.call(method, url, json=body)
            assert w.status_code == write, (url, w.text)
            if write == 403:
                assert w.json()["code"] == code
    if state in ("freeze", "lockout"):
        refreshed = await d.refresh(desktop_http)
        assert refreshed.status_code == 403 and refreshed.json()["code"] == code


async def test_auth_failures(app, client, desktop_http, ctx, clock):
    uid, d, sc, data = await synced(client, desktop_http, ctx)
    assert (await desktop_http.get("/api/v1/sync/projects")).status_code == 401
    bad = SyncClient(desktop_http, token="garbage")
    assert (await bad.call("GET", "/api/v1/sync/projects")).status_code == 401
    # A customer access JWT is not a device token, and the device secret is its own.
    at = client.cookies.get("cbg_at")
    assert (await SyncClient(desktop_http, token=at).call("GET", "/api/v1/sync/projects")).status_code == 401
    claims = jwt.decode(d.access_token, options={"verify_signature": False})
    forged = jwt.encode(claims, ctx.settings.cbg_jwt_secret_customer, algorithm="HS256")
    assert (await SyncClient(desktop_http, token=forged).call("GET", "/api/v1/sync/projects")).status_code == 401
    # Tokens expire after 15 minutes; a refresh mints a new one.
    clock.advance(timedelta(minutes=16))
    assert (await sc.call("GET", "/api/v1/sync/projects")).status_code == 401
    assert (await d.refresh(desktop_http)).status_code == 200
    sc.token = d.access_token
    assert (await sc.call("GET", "/api/v1/sync/projects")).status_code == 200
    # Web sync needs CSRF on writes like any cookie request.
    assert (await client.post("/api/v1/auth/refresh", headers=csrf(client))).status_code == 200
    web = SyncClient(client)
    r = await client.post("/api/v1/sync/projects", json={"project_key": "k1", "kind": "story", "title": "t"})
    assert r.status_code == 403
    assert (await web.call("POST", "/api/v1/sync/projects", json={"project_key": "k1", "kind": "story", "title": "t"})).status_code == 201
    # Staff cookies don't work here either.
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        token = next(c.value for c in a.cookies.jar if c.name == "__Host-cbg_staff")
    r = await desktop_http.get("/api/v1/sync/projects", headers={"Cookie": f"__Host-cbg_staff={token}"})
    assert r.status_code == 401
