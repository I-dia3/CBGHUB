"""Hybrid sync (spec §4): projects, story quota, commits with deterministic
conflict detection, revision trees, history.

Every write requires ``base_revision == head_revision`` under the project row
lock, so nothing is ever silently overwritten. On a stale base the server
classifies with ``branch_core.classify_trees`` (shared with Branch) and
refuses with ``stale_base`` (disjoint) or ``conflict`` (overlapping keys).
The server derives record fingerprints itself from the committed table files.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import branch_core
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import Blob, LicensedDevice, Project, ProjectEntry, ProjectRecord, ProjectRevision, User
from app.errors import ApiError
from app.services import vault
from app.ai import indexer


@dataclass(frozen=True, slots=True)
class Pusher:
    user: User
    device: LicensedDevice | None

    @property
    def via(self) -> str:
        return "device" if self.device else "web"


def entry_kind(path: str) -> str:
    if path == "manifest.json":
        return "manifest"
    if branch_core.is_table_file(path):
        return "table"
    if path == "data/writer-profile.json":
        return "profile"
    if path.startswith("manuscript/"):
        return "prose"
    if path.startswith("assets/maps/"):
        return "map"
    if path.startswith("assets/"):
        return "image"
    return "other"


# ------------------------------------------------------------------- quota --


async def stories_used(session: AsyncSession, user_id: uuid.UUID, *, excluding: uuid.UUID | None = None) -> int:
    stmt = select(func.coalesce(func.sum(Project.story_count), 0)).where(
        Project.user_id == user_id, Project.status == "active"
    )
    if excluding is not None:
        stmt = stmt.where(Project.id != excluding)
    return int(await session.scalar(stmt) or 0)


async def _check_quota(session: AsyncSession, user: User, extra: int, *, excluding: uuid.UUID | None = None) -> None:
    used = await stories_used(session, user.id, excluding=excluding)
    if used + extra > user.story_cloud_quota:
        raise ApiError(
            409,
            "quota_exceeded",
            "You've reached your cloud story limit. Keep this project local-only, or remove another cloud project.",
            stories_used=used,
            story_cloud_quota=user.story_cloud_quota,
        )


# ---------------------------------------------------------------- projects --


async def _lock_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    assert user is not None
    return user


async def title_of(ctx: AppContext, session: AsyncSession, p: Project) -> str:
    _, dek = await vault.vault_key(ctx, session, p.user_id)
    return vault.decrypt_small(dek, b"title|" + p.id.bytes, p.title_enc).decode()


async def create_project(
    ctx: AppContext, session: AsyncSession, pusher: Pusher, *, project_key: str, app_id: str, kind: str, title: str,
    story_count: int,
) -> tuple[Project, bool]:
    """Create (quota-checked) or return the existing project. Returns (project, created)."""
    now = ctx.clock.now()
    user = await _lock_user(session, pusher.user.id)  # serialises quota checks (like Phase 01 seats)
    existing = await session.scalar(
        select(Project).where(Project.user_id == user.id, Project.app_id == app_id, Project.project_key == project_key)
    )
    if existing is not None and existing.status == "active":
        return existing, False
    if existing is not None and existing.kind != kind:
        raise ApiError(409, "kind_mismatch", "A deleted project with this id has another kind.")
    await _check_quota(session, user, story_count)
    _, dek = await vault.vault_key(ctx, session, user.id)
    if existing is not None:  # re-creating a soft-deleted project: start a fresh history
        await session.execute(delete(ProjectRevision).where(ProjectRevision.project_id == existing.id))
        await session.execute(delete(ProjectEntry).where(ProjectEntry.project_id == existing.id))
        await session.execute(delete(ProjectRecord).where(ProjectRecord.project_id == existing.id))
        p = existing
        p.status, p.deleted_at, p.head_revision, p.head_root, p.total_bytes = "active", None, 0, None, 0
        p.story_count, p.updated_at = story_count, now
    else:
        p = Project(
            id=uuid.uuid4(), user_id=user.id, app_id=app_id, project_key=project_key, kind=kind,
            story_count=story_count, title_enc=b"", head_revision=0, total_bytes=0, status="active",
            created_at=now, updated_at=now,
        )
        session.add(p)
    p.title_enc = vault.encrypt_small(dek, b"title|" + p.id.bytes, title.encode())
    await session.commit()
    return p, True


async def get_project(session: AsyncSession, user_id: uuid.UUID, project_id: uuid.UUID, *, lock: bool = False) -> Project:
    stmt = select(Project).where(Project.id == project_id, Project.user_id == user_id)
    p = await session.scalar(stmt.with_for_update() if lock else stmt)
    if p is None or p.status != "active":
        raise ApiError(404, "not_found", "Project not found.")
    return p


async def list_projects(session: AsyncSession, user_id: uuid.UUID) -> list[Project]:
    return list(
        (
            await session.scalars(
                select(Project).where(Project.user_id == user_id, Project.status == "active").order_by(Project.updated_at.desc())
            )
        ).all()
    )


async def delete_project(ctx: AppContext, session: AsyncSession, pusher: Pusher, project_id: uuid.UUID, expected_head: int) -> None:
    p = await get_project(session, pusher.user.id, project_id, lock=True)
    if p.head_revision != expected_head:
        raise ApiError(409, "stale_base", "The project changed since you last synced.", head_revision=p.head_revision)
    p.status, p.deleted_at, p.updated_at = "deleted", ctx.clock.now(), ctx.clock.now()
    await indexer.purge(ctx, session, p)  # vectors go in the same transaction (spec §3.5.4)
    from app.ai import audits  # local import: audits builds on this module

    await audits.purge(ctx, session, p)  # Phase 04: background results and cached audio too
    await session.commit()


async def set_ai_flags(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, project_id: uuid.UUID, *,
                       ai_index: bool | None = None, ai_background: bool | None = None) -> Project:
    """"Include in AI" (D3-14): off purges vectors and background results now; on re-indexes.
    "Background reviews" (D4-1): off purges pending background results and queued reviews."""
    from app.ai import audits  # local import: audits builds on this module

    p = await get_project(session, user_id, project_id, lock=True)
    now = ctx.clock.now()
    if ai_index is not None and p.ai_index != ai_index:
        p.ai_index, p.updated_at = ai_index, now
        if ai_index:
            await indexer.enqueue(ctx, session, p)
        else:
            await indexer.purge(ctx, session, p)
            await audits.purge(ctx, session, p, audio=False)
    if ai_background is not None and p.ai_background != ai_background:
        p.ai_background, p.updated_at = ai_background, now
        if not ai_background:
            await audits.purge(ctx, session, p, audio=False)
    await session.commit()
    return p


# ------------------------------------------------------------------- trees --


def _hex(b: bytes | None) -> str | None:
    return b.hex() if b is not None else None


async def _store_tree(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, tree: dict[str, Any]) -> bytes:
    data = json.dumps(tree, sort_keys=True, separators=(",", ":")).encode()
    h = hashlib.sha256(data).digest()
    if await session.get(Blob, (user_id, h)) is None:
        key_id, dek = await vault.vault_key(ctx, session, user_id)
        sealed = vault.seal(dek, key_id, user_id, h, data)
        okey = vault.object_key(dek, user_id, h)
        await ctx.blob_store.put(okey, sealed)
        session.add(Blob(user_id=user_id, content_hash=h, object_key=okey, size=len(data), stored_size=len(sealed),
                         vault_key_id=key_id, created_at=ctx.clock.now()))
        await session.flush()
    return h


async def load_tree(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, tree_blob: bytes) -> dict[str, Any]:
    return json.loads(await vault.get_blob(ctx, session, user_id, tree_blob))


def _classify_input(tree: dict[str, Any]) -> dict[str, dict[str, bytes]]:
    return {
        "files": {e["path"]: bytes.fromhex(e["sha256"]) for e in tree["entries"]},
        "records": {r["key"]: bytes.fromhex(r["fingerprint"]) for r in tree["records"]},
    }


async def head_tree(session: AsyncSession, p: Project) -> dict[str, Any]:
    entries = (await session.scalars(select(ProjectEntry).where(ProjectEntry.project_id == p.id))).all()
    records = (await session.scalars(select(ProjectRecord).where(ProjectRecord.project_id == p.id))).all()
    return {
        "entries": [{"path": e.path, "sha256": e.blob_hash.hex(), "size": e.size, "kind": e.kind} for e in entries],
        "records": [
            {"key": f"{r.source_path}#{r.table_name}/{r.record_key}", "fingerprint": r.fingerprint.hex()} for r in records
        ],
    }


def _changes(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"key": c["key"], "from": _hex(c["from"]), "to": _hex(c["to"])} for c in items]


# ------------------------------------------------------------------ commit --


@dataclass(frozen=True, slots=True)
class CommitResult:
    revision: int
    root_hash: bytes
    replayed: bool


async def commit(
    ctx: AppContext,
    session: AsyncSession,
    pusher: Pusher,
    project_id: uuid.UUID,
    *,
    base_revision: int,
    idempotency_key: uuid.UUID,
    root_hash: bytes,
    entries: list[tuple[str, bytes, int]],
    client_saved_at: datetime | None,
) -> CommitResult:
    now = ctx.clock.now()
    user_id = pusher.user.id
    p = await get_project(session, user_id, project_id, lock=True)

    replay = await session.scalar(
        select(ProjectRevision).where(
            ProjectRevision.project_id == p.id, ProjectRevision.idempotency_key == idempotency_key
        )
    )
    if replay is not None:
        return CommitResult(replay.revision, replay.root_hash, True)

    # --- validate the snapshot ----------------------------------------------
    paths = [e[0] for e in entries]
    if len(set(paths)) != len(paths):
        raise ApiError(422, "invalid_snapshot", "Duplicate paths in the snapshot.")
    if any(path.startswith(branch_core.PROVENANCE_DIR) for path in paths):
        raise ApiError(422, "invalid_snapshot", "cbg-provenance/ is reserved and is not synced.")
    try:
        computed = bytes(branch_core.archive_hash_from_digests([(path, h) for path, h, _ in entries]))
    except branch_core.BranchCoreError as exc:
        raise ApiError(422, "invalid_snapshot", "Unsafe or invalid path in the snapshot.") from exc
    if computed != root_hash:
        raise ApiError(422, "root_mismatch", "The content root does not match the entries.")
    hashes = [h for _, h, _ in entries]
    rows = {
        b.content_hash: b
        for b in (await session.scalars(select(Blob).where(Blob.user_id == user_id, Blob.content_hash.in_(hashes)))).all()
    }
    absent = [h.hex() for h in hashes if h not in rows]
    if absent:
        raise ApiError(422, "missing_blobs", "Upload these files first.", missing=absent[:2000])
    for path, h, size in entries:
        if rows[h].size != size:
            raise ApiError(422, "invalid_snapshot", f"Size mismatch for {path}.")
    total = sum(size for *_, size in entries)
    if total > ctx.settings.cbg_vault_max_project_bytes:
        raise ApiError(413, "storage_cap_reached", "This project is larger than the per-project limit.",
                       limit=ctx.settings.cbg_vault_max_project_bytes)

    by_path = {path: h for path, h, _ in entries}
    if "manifest.json" not in by_path:
        raise ApiError(422, "invalid_snapshot", "manifest.json is missing.")
    try:
        manifest = branch_core.branch_manifest(await vault.get_blob(ctx, session, user_id, by_path["manifest.json"]))
    except branch_core.BranchCoreError as exc:
        raise ApiError(422, "invalid_snapshot", "manifest.json is not a Branch manifest.") from exc
    if manifest["kind"] != p.kind or manifest["project_id"] != p.project_key:
        raise ApiError(422, "manifest_mismatch", "This snapshot belongs to a different project.")

    # The server derives record fingerprints itself; client claims are never trusted.
    records: list[dict[str, Any]] = []
    for path in sorted(x for x in paths if branch_core.is_table_file(x)):
        try:
            for r in branch_core.table_records(path, await vault.get_blob(ctx, session, user_id, by_path[path])):
                records.append({"key": r["key"], "table": r["table"], "record_key": r["record_key"],
                                "fingerprint": bytes(r["fingerprint"]).hex(), "source": path})
        except branch_core.BranchCoreError as exc:
            raise ApiError(422, "invalid_snapshot", f"{path} is not a Branch table file.") from exc
    story_count = branch_core.story_count(p.kind, paths)
    tree = {
        "entries": sorted(
            ({"path": path, "sha256": h.hex(), "size": size, "kind": entry_kind(path)} for path, h, size in entries),
            key=lambda e: e["path"],
        ),
        "records": sorted(({"key": r["key"], "fingerprint": r["fingerprint"]} for r in records), key=lambda r: r["key"]),
    }

    # --- concurrency: base must be the head ------------------------------------
    if base_revision < 0 or base_revision > p.head_revision:
        raise ApiError(409, "invalid_base", "Unknown base revision.", head_revision=p.head_revision)
    if base_revision < p.head_revision:
        base = await session.scalar(
            select(ProjectRevision).where(ProjectRevision.project_id == p.id, ProjectRevision.revision == base_revision)
        )
        if base_revision > 0 and base is None:
            raise ApiError(409, "base_unavailable", "Your base revision is no longer kept; pull the latest and merge.",
                           head_revision=p.head_revision)
        base_tree = await load_tree(ctx, session, user_id, base.tree_blob) if base else {"entries": [], "records": []}
        theirs = await head_tree(session, p)
        verdict = branch_core.classify_trees(
            _classify_input(base_tree), _classify_input(tree), _classify_input(theirs)
        )
        body: dict[str, Any] = {"head_revision": p.head_revision, "theirs": _changes(verdict["theirs"])}
        if verdict["result"] == "conflict":
            body["conflicts"] = [
                {k: (_hex(c[k]) if k != "key" else c[k]) for k in ("key", "base", "ours", "theirs")}
                for c in verdict["conflicts"]
            ]
            raise ApiError(409, "conflict", "Someone else changed the same items. Resolve and push again.", **body)
        raise ApiError(409, "stale_base", "The project moved on; pull the latest changes and push again.", **body)

    # --- quota (a universe may have gained stories) -----------------------------
    if story_count > p.story_count:
        user = await _lock_user(session, user_id)
        await _check_quota(session, user, story_count, excluding=p.id)

    # --- fast-forward ---------------------------------------------------------
    tree_hash = await _store_tree(ctx, session, user_id, tree)
    new_rev = p.head_revision + 1
    previous = {
        (r.source_path, r.table_name, r.record_key): r
        for r in (await session.scalars(select(ProjectRecord).where(ProjectRecord.project_id == p.id))).all()
    }
    await session.execute(delete(ProjectEntry).where(ProjectEntry.project_id == p.id))
    await session.execute(delete(ProjectRecord).where(ProjectRecord.project_id == p.id))
    session.add_all(ProjectEntry(project_id=p.id, path=e["path"], blob_hash=bytes.fromhex(e["sha256"]), size=e["size"],
                                 kind=e["kind"]) for e in tree["entries"])
    for r in records:
        old = previous.get((r["source"], r["table"], r["record_key"]))
        fp = bytes.fromhex(r["fingerprint"])
        session.add(ProjectRecord(
            project_id=p.id, source_path=r["source"], table_name=r["table"], record_key=r["record_key"],
            fingerprint=fp, updated_revision=old.updated_revision if old and old.fingerprint == fp else new_rev,
        ))
    session.add(ProjectRevision(
        id=uuid.uuid4(), project_id=p.id, revision=new_rev, parent_revision=base_revision, root_hash=root_hash,
        tree_blob=tree_hash, entry_count=len(entries), total_bytes=total, story_count=story_count,
        save_id=manifest["save_id"], idempotency_key=idempotency_key,
        device_id=pusher.device.id if pusher.device else None, via=pusher.via, client_saved_at=client_saved_at,
        created_at=now,
    ))
    p.head_revision, p.head_root, p.total_bytes, p.story_count = new_rev, root_hash, total, story_count
    p.format_version, p.schema_version = manifest["format_version"], manifest["schema_version"]
    p.app_version, p.last_save_id, p.updated_at = manifest["app_version"], manifest["save_id"], now
    await indexer.enqueue(ctx, session, p)  # same transaction as the new head (spec §3.5.1)
    await session.commit()
    return CommitResult(new_rev, root_hash, False)


# ----------------------------------------------------------------- reading --


async def revision(session: AsyncSession, p: Project, number: int) -> ProjectRevision:
    r = await session.scalar(
        select(ProjectRevision).where(ProjectRevision.project_id == p.id, ProjectRevision.revision == number)
    )
    if r is None:
        raise ApiError(404, "not_found", "Revision not found (it may have been removed by retention).")
    return r


async def history(session: AsyncSession, p: Project, *, before: int | None, limit: int) -> list[ProjectRevision]:
    stmt = select(ProjectRevision).where(ProjectRevision.project_id == p.id)
    if before is not None:
        stmt = stmt.where(ProjectRevision.revision < before)
    return list((await session.scalars(stmt.order_by(ProjectRevision.revision.desc()).limit(limit))).all())


async def changes_since(ctx: AppContext, session: AsyncSession, p: Project, since: int) -> list[dict[str, Any]]:
    if since < 0 or since > p.head_revision:
        raise ApiError(400, "invalid_base", "Unknown revision.")
    if since == 0:
        base = {"entries": [], "records": []}
    else:
        base = await load_tree(ctx, session, p.user_id, (await revision(session, p, since)).tree_blob)
    head = await head_tree(session, p)
    return _changes(branch_core.diff_trees(_classify_input(base), _classify_input(head)))
