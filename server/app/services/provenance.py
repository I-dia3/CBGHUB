"""Server-side (custodial, D1) `.branch` signing and the public signature
registry (spec §1.3, §3.6). Every signature CBG issues is recorded, so genuine
signatures can be told apart from forgeries made with a stolen key."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import branch_core
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.context import AppContext
from app.db.models import CreatorStamp, CreatorStampKey, ProvenanceSignature
from app.errors import ApiError
from app.services import stamp_keys, sync, vault


@dataclass(frozen=True, slots=True)
class SignedBlock:
    manifest_bytes: bytes
    signature_bytes: bytes
    creator_stamp_id: str
    stamp_key: int
    signed_at: datetime
    key_certificate: str


async def _sign(
    ctx: AppContext,
    session: AsyncSession,
    pusher: sync.Pusher,
    *,
    archive_hash: bytes,
    entry_count: int,
    branch: dict[str, Any],
    via: str,
    project_id: uuid.UUID | None = None,
    revision: int | None = None,
) -> SignedBlock:
    now = ctx.clock.now()
    signed_at = datetime.fromtimestamp(int(now.timestamp()), UTC)
    stamp = await stamp_keys.stamp_for_user(session, pusher.user.id, lock=True)
    key = await stamp_keys.active_key(session, stamp)
    cert = await stamp_keys.ensure_certificate(ctx, session, stamp, key)
    facts = {
        "app_id": "branch",
        "app_version": branch["app_version"],
        "archive_hash": archive_hash,
        "entry_count": entry_count,
        "format_version": branch["format_version"],
        "kind": branch["kind"],
        "project_id": branch["project_id"],
        "save_id": branch["save_id"],
        "schema_version": branch["schema_version"],
        "creator_stamp_id": stamp.creator_stamp_id,
        "stamp_key": key.key_number,
        "pen_name": stamp.pen_name,
        "signed_at": int(signed_at.timestamp()),
    }
    seed = stamp_keys.open_seed(ctx, stamp, key)
    try:
        manifest_bytes, signature_bytes = branch_core.sign_provenance(facts, seed, cert)
    finally:
        del seed
    session.add(ProvenanceSignature(
        user_id=pusher.user.id, creator_stamp_id=stamp.creator_stamp_id, stamp_key=key.key_number,
        manifest_sha256=hashlib.sha256(manifest_bytes).digest(), archive_hash=archive_hash, signed_at=signed_at,
        project_id=project_id, revision=revision, device_id=pusher.device.id if pusher.device else None, via=via,
    ))
    await session.commit()
    return SignedBlock(bytes(manifest_bytes), bytes(signature_bytes), stamp.creator_stamp_id, key.key_number,
                       signed_at, cert)


async def sign_facts(ctx: AppContext, session: AsyncSession, pusher: sync.Pusher, body: dict[str, Any]) -> SignedBlock:
    """Desktop/web computed the content root locally with branch_core."""
    branch = {k: body[k] for k in ("app_version", "format_version", "kind", "project_id", "save_id", "schema_version")}
    return await _sign(ctx, session, pusher, archive_hash=body["archive_hash"], entry_count=body["entry_count"],
                       branch=branch, via=pusher.via)


async def sign_revision(
    ctx: AppContext, session: AsyncSession, pusher: sync.Pusher, project_id: uuid.UUID, number: int
) -> SignedBlock:
    """Sign a synced revision using the server's OWN stored content root."""
    p = await sync.get_project(session, pusher.user.id, project_id)
    rev = await sync.revision(session, p, number)
    tree = await sync.load_tree(ctx, session, p.user_id, rev.tree_blob)
    manifest_hash = next(bytes.fromhex(e["sha256"]) for e in tree["entries"] if e["path"] == "manifest.json")
    branch = branch_core.branch_manifest(await vault.get_blob(ctx, session, p.user_id, manifest_hash))
    return await _sign(ctx, session, pusher, archive_hash=rev.root_hash, entry_count=rev.entry_count,
                       branch=dict(branch), via="revision", project_id=p.id, revision=rev.revision)


async def registry_lookup(session: AsyncSession, manifest_sha256: bytes) -> dict[str, Any]:
    sig = await session.scalar(
        select(ProvenanceSignature).where(ProvenanceSignature.manifest_sha256 == manifest_sha256)
    )
    if sig is None:
        return {"issued": False}
    key = await session.scalar(
        select(CreatorStampKey)
        .join(CreatorStamp, CreatorStamp.id == CreatorStampKey.stamp_id)
        .where(CreatorStamp.creator_stamp_id == sig.creator_stamp_id, CreatorStampKey.key_number == sig.stamp_key)
    )
    if key is None:
        raise ApiError(500, "registry_inconsistent", "Signature registry is inconsistent.")
    after_compromise = key.compromised_at is not None and sig.signed_at >= key.compromised_at
    return {
        "issued": True,
        "signed_at": sig.signed_at,
        "creator_stamp_id": sig.creator_stamp_id,
        "stamp_key": sig.stamp_key,
        "key_status": key.status,
        "signed_after_compromise": after_compromise,
    }
