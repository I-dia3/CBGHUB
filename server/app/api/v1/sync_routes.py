"""Sync vault, provenance signing, Creator Stamp keys (Phase 02, spec §4.2)."""

from __future__ import annotations

import base64
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_ctx, get_session, request_meta
from app.api.sync_schemas import (
    AuthorityKeyOut,
    AuthorityKeysOut,
    BlobPutOut,
    ChangeOut,
    ChangesOut,
    CommitIn,
    CommitOut,
    MissingIn,
    MissingOut,
    ProjectCreateIn,
    ProjectListOut,
    ProjectOut,
    ProjectPatchIn,
    ProvenanceSignIn,
    ProvenanceSignOut,
    PublicStampOut,
    QuotaOut,
    RegistryOut,
    RevisionListOut,
    RevisionOut,
    RevisionTreeOut,
    RotateIn,
    RotateOut,
    TreeEntryOut,
    TreeRecordOut,
)
from app.api.v1.customer_deps import CustomerPrincipal, current_customer, customer_csrf
from app.api.v1.sync_deps import SyncPrincipal, sync_read, sync_write
from app.context import AppContext
from app.db.models import Project, ProjectRevision, User
from app.errors import ApiError
from app.ai import audits, indexer
from app.services import provenance, stamp_keys, sync, vault
from app.services.audit import Actor

router = APIRouter(tags=["sync"])
P = "/api/v1/sync"


def _hash(hex64: str) -> bytes:
    return bytes.fromhex(hex64)


async def project_out(ctx: AppContext, session: AsyncSession, p: Project) -> ProjectOut:
    return ProjectOut(
        id=p.id,
        project_key=p.project_key,
        kind=p.kind,
        title=await sync.title_of(ctx, session, p),
        story_count=p.story_count,
        head_revision=p.head_revision,
        head_root=p.head_root.hex() if p.head_root else None,
        last_save_id=p.last_save_id,
        format_version=p.format_version,
        schema_version=p.schema_version,
        app_version=p.app_version,
        total_bytes=p.total_bytes,
        created_at=p.created_at,
        updated_at=p.updated_at,
        ai_index=p.ai_index,
        ai_state=(await indexer.status(session, p, ctx.embedder.model_id)).state,
        ai_background=p.ai_background,
        ai_results_pending=await audits.pending_count(session, p),
    )


def revision_out(r: ProjectRevision) -> RevisionOut:
    return RevisionOut(
        revision=r.revision,
        parent_revision=r.parent_revision,
        root_hash=r.root_hash.hex(),
        entry_count=r.entry_count,
        total_bytes=r.total_bytes,
        story_count=r.story_count,
        save_id=r.save_id,
        via=r.via,
        created_at=r.created_at,
    )


# ------------------------------------------------------------------ vault ---


@router.get(f"{P}/quota", response_model=QuotaOut)
async def quota(
    p: SyncPrincipal = Depends(sync_read), ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> QuotaOut:
    s = ctx.settings
    return QuotaOut(
        stories_used=await sync.stories_used(session, p.pusher.user.id),
        story_cloud_quota=p.pusher.user.story_cloud_quota,
        bytes_used=await vault.bytes_used(session, p.pusher.user.id),
        max_blob_bytes=s.cbg_vault_max_blob_bytes,
        max_project_bytes=s.cbg_vault_max_project_bytes,
        max_user_bytes=s.cbg_vault_max_user_bytes,
    )


@router.get(f"{P}/projects", response_model=ProjectListOut)
async def list_projects(
    p: SyncPrincipal = Depends(sync_read), ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> ProjectListOut:
    return ProjectListOut(
        items=[await project_out(ctx, session, x) for x in await sync.list_projects(session, p.pusher.user.id)]
    )


@router.post(f"{P}/projects", response_model=ProjectOut)
async def create_project(
    body: ProjectCreateIn,
    response: Response,
    p: SyncPrincipal = Depends(sync_write),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> ProjectOut:
    project, created = await sync.create_project(
        ctx, session, p.pusher, project_key=body.project_key, app_id=body.app_id, kind=body.kind, title=body.title,
        story_count=body.story_count,
    )
    response.status_code = 201 if created else 200
    return await project_out(ctx, session, project)


@router.get(f"{P}/projects/{{project_id}}", response_model=ProjectOut)
async def get_project(
    project_id: uuid.UUID,
    p: SyncPrincipal = Depends(sync_read),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> ProjectOut:
    return await project_out(ctx, session, await sync.get_project(session, p.pusher.user.id, project_id))


@router.patch(f"{P}/projects/{{project_id}}", response_model=ProjectOut)
async def patch_project(
    project_id: uuid.UUID,
    body: ProjectPatchIn,
    p: SyncPrincipal = Depends(sync_write),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> ProjectOut:
    """"Include in AI" (D3-14) and "Background reviews" (D4-1). Turning either off deletes what it
    produced immediately (search index and/or pending background results)."""
    project = await sync.set_ai_flags(ctx, session, p.pusher.user.id, project_id, ai_index=body.ai_index,
                                      ai_background=body.ai_background)
    return await project_out(ctx, session, project)


@router.delete(f"{P}/projects/{{project_id}}", status_code=204)
async def delete_project(
    project_id: uuid.UUID,
    if_match: int = Header(..., alias="If-Match", description="The head revision you last synced"),
    p: SyncPrincipal = Depends(sync_write),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await sync.delete_project(ctx, session, p.pusher, project_id, if_match)
    return Response(status_code=204)


@router.post(f"{P}/blobs/missing", response_model=MissingOut)
async def missing_blobs(
    body: MissingIn, p: SyncPrincipal = Depends(sync_write), session: AsyncSession = Depends(get_session)
) -> MissingOut:
    """Which of these content hashes does THIS account not hold yet? (never cross-user)"""
    gone = await vault.missing(session, p.pusher.user.id, [_hash(h) for h in body.hashes])
    return MissingOut(missing=[h.hex() for h in gone])


@router.put(f"{P}/blobs/{{sha256}}", response_model=BlobPutOut)
async def put_blob(
    sha256: str,
    request: Request,
    p: SyncPrincipal = Depends(sync_write),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> BlobPutOut:
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise ApiError(422, "validation_error", "Path must be a lower-case SHA-256 hex digest.")
    cap = ctx.settings.cbg_vault_max_blob_bytes
    if int(request.headers.get("content-length") or 0) > cap:
        raise ApiError(413, "storage_cap_reached", "This file is larger than the per-file limit.", limit=cap)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > cap:
            raise ApiError(413, "storage_cap_reached", "This file is larger than the per-file limit.", limit=cap)
    stored = await vault.put_blob(ctx, session, p.pusher.user.id, _hash(sha256), bytes(data))
    return BlobPutOut(sha256=sha256, stored=stored)


@router.get(f"{P}/blobs/{{sha256}}", response_class=Response)
async def get_blob(
    sha256: str,
    p: SyncPrincipal = Depends(sync_read),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        h = _hash(sha256)
    except ValueError:
        raise ApiError(404, "not_found", "Not found.") from None
    data = await vault.get_blob(ctx, session, p.pusher.user.id, h)
    return Response(data, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})


# -------------------------------------------------------------- revisions ---


@router.post(f"{P}/projects/{{project_id}}/revisions", response_model=CommitOut, status_code=201)
async def commit(
    project_id: uuid.UUID,
    body: CommitIn,
    response: Response,
    p: SyncPrincipal = Depends(sync_write),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> CommitOut:
    """Fast-forward only. A stale base gets 409 `stale_base` (disjoint changes)
    or 409 `conflict` (overlapping keys listed); nothing is written."""
    result = await sync.commit(
        ctx, session, p.pusher, project_id,
        base_revision=body.base_revision,
        idempotency_key=body.idempotency_key,
        root_hash=_hash(body.root_hash),
        entries=[(e.path, _hash(e.sha256), e.size) for e in body.entries],
        client_saved_at=body.client_saved_at,
    )
    if result.replayed:
        response.status_code = 200
    return CommitOut(revision=result.revision, root_hash=result.root_hash.hex(), replayed=result.replayed)


@router.get(f"{P}/projects/{{project_id}}/revisions", response_model=RevisionListOut)
async def revisions(
    project_id: uuid.UUID,
    before: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=200),
    p: SyncPrincipal = Depends(sync_read),
    session: AsyncSession = Depends(get_session),
) -> RevisionListOut:
    proj = await sync.get_project(session, p.pusher.user.id, project_id)
    return RevisionListOut(items=[revision_out(r) for r in await sync.history(session, proj, before=before, limit=limit)])


@router.get(f"{P}/projects/{{project_id}}/revisions/{{number}}", response_model=RevisionTreeOut)
async def revision_tree(
    project_id: uuid.UUID,
    number: int,
    p: SyncPrincipal = Depends(sync_read),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> RevisionTreeOut:
    proj = await sync.get_project(session, p.pusher.user.id, project_id)
    r = await sync.revision(session, proj, number)
    tree = await sync.load_tree(ctx, session, proj.user_id, r.tree_blob)
    return RevisionTreeOut(
        **revision_out(r).model_dump(),
        entries=[TreeEntryOut(**e) for e in tree["entries"]],
        records=[TreeRecordOut(**x) for x in tree["records"]],
    )


@router.get(f"{P}/projects/{{project_id}}/changes", response_model=ChangesOut)
async def changes(
    project_id: uuid.UUID,
    since: int = Query(..., ge=0),
    p: SyncPrincipal = Depends(sync_read),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> ChangesOut:
    proj = await sync.get_project(session, p.pusher.user.id, project_id)
    items = await sync.changes_since(ctx, session, proj, since)
    return ChangesOut(since=since, head_revision=proj.head_revision, changes=[ChangeOut(**c) for c in items])


# ------------------------------------------------------------- provenance ---


def _signed_out(b: provenance.SignedBlock) -> ProvenanceSignOut:
    return ProvenanceSignOut(
        manifest=base64.b64encode(b.manifest_bytes).decode(),
        signature=base64.b64encode(b.signature_bytes).decode(),
        creator_stamp_id=b.creator_stamp_id,
        stamp_key=b.stamp_key,
        signed_at=b.signed_at,
        key_certificate=b.key_certificate,
    )


@router.post(f"{P}/projects/{{project_id}}/revisions/{{number}}/sign", response_model=ProvenanceSignOut, tags=["provenance"])
async def sign_revision(
    project_id: uuid.UUID,
    number: int,
    p: SyncPrincipal = Depends(sync_write),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> ProvenanceSignOut:
    """Sign a synced revision with the server's own stored content root."""
    return _signed_out(await provenance.sign_revision(ctx, session, p.pusher, project_id, number))


@router.post("/api/v1/provenance/sign", response_model=ProvenanceSignOut, tags=["provenance"])
async def sign(
    body: ProvenanceSignIn,
    p: SyncPrincipal = Depends(sync_write),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> ProvenanceSignOut:
    """Sign a content root the client computed with branch_core."""
    facts = body.model_dump()
    facts["archive_hash"] = _hash(body.archive_hash)
    return _signed_out(await provenance.sign_facts(ctx, session, p.pusher, facts))


@router.get("/api/v1/provenance/{manifest_sha256}", response_model=RegistryOut, tags=["provenance"])
async def registry(manifest_sha256: str, session: AsyncSession = Depends(get_session)) -> RegistryOut:
    """Public: did CBG issue the signature over this provenance manifest?"""
    try:
        h = bytes.fromhex(manifest_sha256)
    except ValueError:
        raise ApiError(404, "not_found", "Not found.") from None
    if len(h) != 32:
        raise ApiError(404, "not_found", "Not found.")
    return RegistryOut(**await provenance.registry_lookup(session, h))


@router.get("/api/v1/stamps/{creator_stamp_id}", response_model=PublicStampOut, tags=["provenance"])
async def public_stamp(
    creator_stamp_id: str, ctx: AppContext = Depends(get_ctx), session: AsyncSession = Depends(get_session)
) -> PublicStampOut:
    """Public: pen name and the full key history (with certificates)."""
    data = await stamp_keys.public_stamp(ctx, session, creator_stamp_id)
    return PublicStampOut(**data)  # type: ignore[arg-type]


@router.get("/.well-known/cbg-stamp-authority-keys.json", response_model=AuthorityKeysOut, tags=["meta"])
async def authority_keys(response: Response, ctx: AppContext = Depends(get_ctx)) -> AuthorityKeysOut:
    response.headers["Cache-Control"] = "public, max-age=3600"
    return AuthorityKeysOut(
        keys=[AuthorityKeyOut(kid=k, alg="Ed25519", public_key=stamp_keys.b64u(pk)) for k, pk in stamp_keys.authority_keys(ctx)]
    )


@router.get("/api/v1/me/stamp", response_model=PublicStampOut, tags=["account"])
async def my_stamp(
    principal: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> PublicStampOut:
    stamp = await stamp_keys.stamp_for_user(session, principal.user.id)
    return PublicStampOut(**await stamp_keys.public_stamp(ctx, session, stamp.creator_stamp_id))  # type: ignore[arg-type]


@router.post("/api/v1/me/stamp/rotate", response_model=RotateOut, dependencies=[Depends(customer_csrf)], tags=["account"])
async def rotate_my_key(
    body: RotateIn,
    request: Request,
    principal: CustomerPrincipal = Depends(current_customer),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> RotateOut:
    """Self-service rotation; requires re-entering the password (D-P10)."""
    user = await session.scalar(select(User).where(User.id == principal.user.id).with_for_update())
    assert user is not None
    if not await ctx.passwords.verify(user.password_hash, body.password):
        raise ApiError(403, "reauth_failed", "That password is not correct.")
    stamp = await stamp_keys.stamp_for_user(session, user.id, lock=True)
    r = await stamp_keys.rotate(
        ctx, session, stamp, actor=Actor(None, f"customer:{user.id}", None),
        reason="Customer self-service signing key rotation", meta=request_meta(request), target_user=user.id,
    )
    await session.commit()
    return RotateOut(retired_key=r.retired, active_key=r.active)

