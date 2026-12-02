"""Ops jobs (CLI-run until the Phase 04 job runner): vault GC and KEK re-wrap."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import Blob, CreatorStamp, CreatorStampKey, Project, ProjectEntry, ProjectRevision, VaultKey
from app.security.keywrap import rewrap_envelope, stamp_envelope_aad
from app.services import audit, sync
from app.services.audit import Actor, RequestMeta
from app.services.vault import _vault_aad

# Blobs younger than this are never swept: an upload may still be waiting for its commit.
UPLOAD_GRACE = timedelta(days=1)


@dataclass
class GcReport:
    revisions_deleted: int = 0
    projects_purged: int = 0
    blobs_deleted: int = 0
    bytes_freed: int = 0
    dry_run: bool = False
    users: set[uuid.UUID] = field(default_factory=set)


async def gc_vault(ctx: AppContext, session: AsyncSession, *, actor: Actor, dry_run: bool = False) -> GcReport:
    """D-P8: keep 90 days of revisions and always the last 50 (and the head);
    purge projects soft-deleted for 30 days; then sweep unreferenced blobs."""
    s = ctx.settings
    now = ctx.clock.now()
    report = GcReport(dry_run=dry_run)
    cutoff = now - timedelta(days=s.cbg_revision_retention_days)
    purge_before = now - timedelta(days=s.cbg_deleted_project_purge_days)

    doomed_revisions: set[uuid.UUID] = set()
    purged_projects: set[uuid.UUID] = set()
    projects = (await session.scalars(select(Project).with_for_update())).all()
    for p in projects:
        report.users.add(p.user_id)
        if p.status == "deleted" and p.deleted_at and p.deleted_at < purge_before:
            report.projects_purged += 1
            purged_projects.add(p.id)
            if not dry_run:
                await session.delete(p)  # cascades revisions, entries, records
            continue
        revs = (
            await session.scalars(
                select(ProjectRevision).where(ProjectRevision.project_id == p.id).order_by(ProjectRevision.revision.desc())
            )
        ).all()
        for i, r in enumerate(revs):
            keep = i < s.cbg_revision_keep_min or r.created_at >= cutoff or r.revision == p.head_revision
            if not keep:
                report.revisions_deleted += 1
                doomed_revisions.add(r.id)
                if not dry_run:
                    await session.delete(r)
    if not dry_run:
        await session.flush()

    # Mark: every blob referenced by a retained revision tree (and the trees themselves).
    # Planned deletions are excluded explicitly so a dry run reports what a real run would do.
    users = {u for (u,) in (await session.execute(select(Blob.user_id).distinct())).all()}
    for user_id in users:
        live: set[bytes] = set()
        rows = (
            await session.execute(
                select(ProjectRevision.id, ProjectRevision.tree_blob)
                .join(Project, Project.id == ProjectRevision.project_id)
                .where(Project.user_id == user_id)
            )
        ).all()
        for rev_id, tree_hash in rows:
            if rev_id in doomed_revisions:
                continue
            live.add(tree_hash)
            tree = await sync.load_tree(ctx, session, user_id, tree_hash)
            live.update(bytes.fromhex(e["sha256"]) for e in tree["entries"])
        heads = (
            await session.execute(
                select(ProjectEntry.project_id, ProjectEntry.blob_hash)
                .join(Project, Project.id == ProjectEntry.project_id)
                .where(Project.user_id == user_id)
            )
        ).all()
        live.update(h for pid, h in heads if pid not in purged_projects)
        # Sweep.
        for b in (await session.scalars(select(Blob).where(Blob.user_id == user_id))).all():
            if b.content_hash in live or b.created_at > now - UPLOAD_GRACE:
                continue
            report.blobs_deleted += 1
            report.bytes_freed += b.size
            if not dry_run:
                await ctx.blob_store.delete(b.object_key)
                await session.execute(
                    delete(Blob).where(Blob.user_id == user_id, Blob.content_hash == b.content_hash)
                )
    if not dry_run:
        await audit.append(
            session,
            now=now,
            actor=actor,
            category="system",
            action="system.vault_gc",
            reason="Scheduled vault retention and garbage collection",
            meta=RequestMeta(),
            after={
                "revisions_deleted": report.revisions_deleted,
                "projects_purged": report.projects_purged,
                "blobs_deleted": report.blobs_deleted,
                "bytes_freed": report.bytes_freed,
            },
        )
        await session.commit()
    else:
        await session.rollback()
    return report


async def rewrap_keys(ctx: AppContext, session: AsyncSession, *, actor: Actor) -> dict[str, int]:
    """Re-wrap every vault key and stamp key envelope under the current KEK
    (`CBG_KEK`/`CBG_KEK_ID`); old KEKs must be listed in `CBG_KEK_RETIRED`.
    Data and private-key ciphertexts are unchanged (only wrapped DEKs move)."""
    target = ctx.key_wrapper.kek_id
    counts = {"vault_keys": 0, "stamp_keys": 0}
    for vk in (await session.scalars(select(VaultKey).with_for_update())).all():
        if vk.key_envelope.get("kek_id") != target:
            env = rewrap_envelope(vk.key_envelope, _vault_aad(vk.user_id, vk.key_id), ctx.key_wrapper)
            vk.key_envelope = env
            counts["vault_keys"] += 1
    rows = (
        await session.execute(
            select(CreatorStampKey, CreatorStamp.creator_stamp_id)
            .join(CreatorStamp, CreatorStamp.id == CreatorStampKey.stamp_id)
            .with_for_update(of=CreatorStampKey)
        )
    ).all()
    for key, stamp_id in rows:
        if key.key_envelope.get("kek_id") != target:
            aad = stamp_envelope_aad(key.key_envelope, stamp_id, key.key_number)
            key.key_envelope = rewrap_envelope(key.key_envelope, aad, ctx.key_wrapper)
            counts["stamp_keys"] += 1
    await audit.append(
        session,
        now=ctx.clock.now(),
        actor=actor,
        category="system",
        action="system.kek_rewrap",
        reason=f"Re-wrap key envelopes under KEK {target}",
        meta=RequestMeta(),
        after=counts,
    )
    await session.commit()
    return counts
