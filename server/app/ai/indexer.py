"""Incremental, per-user indexing of synced projects (spec §3.5).

1. ``sync.commit`` calls :func:`enqueue` in the SAME transaction as the new
   head; a newer revision supersedes a queued older job.
2. The worker claims jobs with ``FOR UPDATE SKIP LOCKED`` and diffs the head
   against ``rag_sources``: unchanged content keys are skipped (no decrypt, no
   embed), changed or new sources are chunked/rendered and embedded OUTSIDE any
   transaction, then replaced atomically one source at a time; gone sources are
   deleted. A crash loses at most one source's work; retries back off and the
   job fails after ``CBG_INDEX_MAX_ATTEMPTS``.
3. :func:`purge` deletes a project's vectors in the caller's transaction
   (soft-delete, ``ai_index=false``); a hard purge cascades.

Only vectors, UTF-16 offsets and SHA-256s are written. Never text.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import branch_core
from sqlalchemy import and_, delete, exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.canon import CARD_TABLES, Canon, load_canon, render_card
from app.ai.embedder import Embedder, to_pgvector
from app.ai.rls import as_user
from app.context import AppContext
from app.db.models import IndexJob, Project, RagChunk, RagSource
from app.services import vault

log = logging.getLogger("cbg.ai.indexer")


# ---------------------------------------------------------------- enqueue ---


async def enqueue(ctx: AppContext, session: AsyncSession, p: Project) -> None:
    """Queue (re)indexing of ``p`` at its head, in the caller's transaction."""
    if not p.ai_index or p.status != "active" or p.head_revision == 0:
        return
    now = ctx.clock.now()
    await session.execute(
        update(IndexJob)
        .where(IndexJob.project_id == p.id, IndexJob.status == "queued")
        .values(status="superseded", finished_at=now)
    )
    session.add(IndexJob(
        id=uuid.uuid4(), project_id=p.id, user_id=p.user_id, target_revision=p.head_revision, status="queued",
        attempts=0, run_after=now, created_at=now, sources_changed=0, embedded_chunks=0,
    ))
    await session.flush()


async def purge(ctx: AppContext, session: AsyncSession, p: Project) -> None:
    """Delete every vector of ``p`` now, in the caller's transaction (spec §3.5.4)."""
    now = ctx.clock.now()
    await as_user(session, p.user_id)
    await session.execute(delete(RagChunk).where(RagChunk.project_id == p.id))
    await session.execute(delete(RagSource).where(RagSource.project_id == p.id))
    await session.execute(
        update(IndexJob)
        .where(IndexJob.project_id == p.id, IndexJob.status.in_(("queued", "running")))
        .values(status="superseded", finished_at=now, locked_by=None)
    )


def words_changed(old: str | None, new: str) -> int:
    """Roughly how many words an edit touched: the larger of the words added and removed (order ignored)."""
    a = Counter(re.findall(r"\w+", (old or "").lower()))
    b = Counter(re.findall(r"\w+", new.lower()))
    return max(sum((b - a).values()), sum((a - b).values()))


# ----------------------------------------------------------------- status ---


@dataclass(frozen=True, slots=True)
class IndexStatus:
    indexed_revision: int
    head_revision: int
    state: str  # off | empty | updating | up_to_date | failed
    sources: int
    chunks: int


async def status(session: AsyncSession, p: Project, model_id: str) -> IndexStatus:
    await as_user(session, p.user_id)
    sources = int(await session.scalar(
        select(func.count()).select_from(RagSource).where(RagSource.project_id == p.id, RagSource.model_id == model_id)
    ) or 0)
    chunks = int(await session.scalar(
        select(func.count()).select_from(RagChunk).where(RagChunk.project_id == p.id, RagChunk.model_id == model_id)
    ) or 0)
    indexed = int(await session.scalar(
        select(func.coalesce(func.max(IndexJob.target_revision), 0)).where(
            IndexJob.project_id == p.id, IndexJob.status == "done"
        )
    ) or 0)
    pending = bool(await session.scalar(
        select(exists().where(IndexJob.project_id == p.id, IndexJob.status.in_(("queued", "running"))))
    ))
    last = await session.scalar(
        select(IndexJob.status).where(IndexJob.project_id == p.id, IndexJob.status.in_(("done", "failed")))
        .order_by(IndexJob.finished_at.desc().nulls_last()).limit(1)
    )
    if not p.ai_index:
        state, indexed = "off", 0
    elif p.head_revision == 0:
        state = "empty"
    elif pending:
        state = "updating"
    elif indexed >= p.head_revision:
        state = "up_to_date"
    elif last == "failed":
        state = "failed"
    else:
        state = "updating"
    return IndexStatus(min(indexed, p.head_revision), p.head_revision, state, sources, chunks)


# ------------------------------------------------------------------ claim ---


async def claim(ctx: AppContext, worker_id: str) -> uuid.UUID | None:
    now = ctx.clock.now()
    stale = now - timedelta(seconds=ctx.settings.cbg_index_lease_seconds)
    other = IndexJob.__table__.alias("other")
    busy = exists().where(
        other.c.project_id == IndexJob.project_id, other.c.status == "running", other.c.locked_at >= stale,
        other.c.id != IndexJob.id,
    )
    async with ctx.sessionmaker() as session:
        job = await session.scalar(
            select(IndexJob)
            .where(
                or_(
                    and_(IndexJob.status == "queued", IndexJob.run_after <= now),
                    and_(IndexJob.status == "running", IndexJob.locked_at < stale),
                ),
                ~busy,
            )
            .order_by(IndexJob.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        job.status, job.locked_by, job.locked_at, job.attempts = "running", worker_id, now, job.attempts + 1
        await session.commit()
        return job.id


# -------------------------------------------------------------------- run ---


class _Abort(Exception):
    """The project was deleted or excluded while the job ran."""


@dataclass
class _Work:
    key: str
    kind: str
    content_key: bytes
    text: str
    meta: dict[str, Any]


def _sha(s: str) -> bytes:
    return hashlib.sha256(s.encode("utf-8")).digest()


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _card_chunks(card: str) -> list[tuple[int, int, int]]:
    """Cards are short; a long one is split on line boundaries (UTF-16 offsets)."""
    out: list[tuple[int, int, int]] = []
    start = 0
    pos = 0
    for line in card.splitlines(keepends=True):
        n = _utf16_len(line)
        if pos + n - start > branch_core.CHUNK_MAX and pos > start:
            out.append((len(out), start, pos))
            start = pos
        pos += n
    if pos > start:
        out.append((len(out), start, pos))
    return [(i, s, e) for i, s, e in out if e > s]


def _desired(canon: Canon) -> dict[str, tuple[str, bytes, dict[str, Any]]]:
    out: dict[str, tuple[str, bytes, dict[str, Any]]] = {}
    for sc in canon.scenes.values():
        out[f"scene:{sc.id}"] = ("scene", sc.blob_hash, {
            "story_id": sc.story_id, "chapter_id": sc.chapter_id, "scene_id": sc.id})
    for rec in canon.records.values():
        if rec.table not in CARD_TABLES:
            continue
        card = render_card(canon, rec)
        out[f"record:{rec.ref}"] = ("record", _sha("card-v1\n" + card), {
            "story_id": rec.story_id, "table_name": rec.table, "record_key": rec.key, "card": card})
    return out


async def _lock_project(session: AsyncSession, project_id: uuid.UUID) -> Project:
    p = await session.scalar(select(Project).where(Project.id == project_id).with_for_update())
    if p is None or p.status != "active" or not p.ai_index:
        raise _Abort
    return p


async def run_job(ctx: AppContext, embedder: Embedder, job_id: uuid.UUID) -> str:
    """Run one claimed job. Returns its final status."""
    model_id = embedder.model_id
    now = ctx.clock.now
    async with ctx.sessionmaker() as session:
        job = await session.get(IndexJob, job_id)
        assert job is not None
        p = await session.get(Project, job.project_id)
        if p is None or p.status != "active" or not p.ai_index:
            job.status, job.finished_at, job.locked_by = "superseded", now(), None
            await session.commit()
            return "superseded"
        user_id, project_id, revision = p.user_id, p.id, p.head_revision
        try:
            canon = await load_canon(ctx, session, p)
            desired = _desired(canon)
            await as_user(session, user_id)
            existing = {
                k: ck for k, ck in (await session.execute(
                    select(RagSource.source_key, RagSource.content_key)
                    .where(RagSource.project_id == project_id, RagSource.model_id == model_id)
                )).all()
            }
            work: list[_Work] = []
            for key, (kind, ck, meta) in sorted(desired.items()):
                if existing.get(key) == ck:
                    continue  # unchanged: no decrypt, no embed
                if kind == "scene":
                    prose = await canon.prose(session, meta["scene_id"])
                    old = None
                    if existing.get(key):
                        try:
                            old = (await vault.get_blob(ctx, session, user_id, existing[key])).decode("utf-8", errors="replace")
                        except Exception:  # noqa: BLE001 - the earlier text may be gone: count the scene as all new
                            old = None
                    meta["words_changed"] = words_changed(old, prose or "")
                    work.append(_Work(key, kind, ck, prose or "", meta))
                else:
                    work.append(_Work(key, kind, ck, meta.pop("card"), meta))
            gone = [k for k in existing if k not in desired]
            await session.commit()  # no transaction is held while embedding
        except Exception:
            await session.rollback()
            return await _fail(ctx, job_id, "read_failed")

    embedded = 0
    try:
        for w in work:
            spans = (
                [tuple(c) for c in branch_core.chunk_scene(w.text)] if w.kind == "scene" else _card_chunks(w.text)
            )
            slices = [branch_core.utf16_slice(w.text, s, e) for _, s, e in spans]
            vectors = await embedder.embed_documents(slices) if slices else []
            async with ctx.sessionmaker() as session:
                await _lock_project(session, project_id)
                await as_user(session, user_id)
                await session.execute(delete(RagChunk).where(
                    RagChunk.project_id == project_id, RagChunk.source_key == w.key, RagChunk.model_id == model_id))
                await session.execute(delete(RagSource).where(
                    RagSource.project_id == project_id, RagSource.source_key == w.key, RagSource.model_id == model_id))
                for (idx, s, e), sl, vec in zip(spans, slices, vectors, strict=True):
                    await session.execute(
                        text(
                            "INSERT INTO rag_chunks (user_id, project_id, source_key, model_id, chunk_index, char_start,"
                            " char_end, text_sha256, token_estimate, embedding) VALUES (:u, :p, :k, :m, :i, :s, :e,"
                            " :h, :t, CAST(CAST(:v AS text) AS halfvec))"
                        ),
                        {"u": user_id, "p": project_id, "k": w.key, "m": model_id, "i": idx, "s": s, "e": e,
                         "h": _sha(sl), "t": max(1, len(sl) // 4), "v": to_pgvector(vec)},
                    )
                session.add(RagSource(
                    project_id=project_id, source_key=w.key, model_id=model_id, user_id=user_id, kind=w.kind,
                    story_id=w.meta.get("story_id"), chapter_id=w.meta.get("chapter_id"),
                    scene_id=w.meta.get("scene_id"), table_name=w.meta.get("table_name"),
                    record_key=w.meta.get("record_key"), content_key=w.content_key, indexed_revision=revision,
                    chunk_count=len(spans), updated_at=now(),
                ))
                await session.commit()
            embedded += len(spans)
        if gone:
            async with ctx.sessionmaker() as session:
                await _lock_project(session, project_id)
                await as_user(session, user_id)
                await session.execute(delete(RagChunk).where(
                    RagChunk.project_id == project_id, RagChunk.model_id == model_id, RagChunk.source_key.in_(gone)))
                await session.execute(delete(RagSource).where(
                    RagSource.project_id == project_id, RagSource.model_id == model_id, RagSource.source_key.in_(gone)))
                await session.commit()
    except _Abort:
        async with ctx.sessionmaker() as session:
            await session.execute(update(IndexJob).where(IndexJob.id == job_id).values(
                status="superseded", finished_at=now(), locked_by=None))
            await session.commit()
        return "superseded"
    except Exception as exc:  # noqa: BLE001 - recorded as a code, never with content
        log.warning("index job failed", extra={"cbg": {"job_id": str(job_id), "error": type(exc).__name__}})
        return await _fail(ctx, job_id, type(exc).__name__[:60], embedded=embedded, changed=len(work))

    async with ctx.sessionmaker() as session:
        await session.execute(update(IndexJob).where(IndexJob.id == job_id).values(
            status="done", finished_at=now(), locked_by=None, error_code=None,
            sources_changed=len(work) + len(gone), embedded_chunks=embedded))
        await session.commit()
    # Phase 04: scenes whose prose or card changed may queue a background review (never on a project's
    # first full index: turning reviews on does not re-review history; a manual review covers that).
    # Phase 13 Stage 1: a completed scene qualifies on any change; a drafting scene once enough words changed.
    if existing:
        moved = {w.key.split(":", 1)[1]: int(w.meta.get("words_changed", 0)) for w in work if w.kind == "scene"}
        changed = set(moved)
        changed |= {str(w.meta.get("record_key")) for w in work
                    if w.kind == "record" and w.meta.get("table_name") == "manuscript_scenes"}
        least = ctx.settings.cbg_audit_min_words_changed
        qualifying = set()
        for sid in changed:
            r = canon.record("manuscript_scene", sid)
            status = r.data.get("status") if r else None
            if status == "completed" or (r and status != "planned" and moved.get(sid, 0) >= least):
                qualifying.add(sid)
        if qualifying:
            from app.ai import audits  # local: audits builds on the service layer, which imports this module

            await audits.on_indexed(ctx, project_id, qualifying)
    log.info("index job done", extra={"cbg": {
        "job_id": str(job_id), "project_id": str(project_id), "revision": revision,
        "sources_changed": len(work) + len(gone), "embedded_chunks": embedded}})
    return "done"


async def _fail(ctx: AppContext, job_id: uuid.UUID, code: str, *, embedded: int = 0, changed: int = 0) -> str:
    now = ctx.clock.now()
    async with ctx.sessionmaker() as session:
        job = await session.get(IndexJob, job_id, with_for_update=True)
        assert job is not None
        job.locked_by, job.error_code = None, code
        job.embedded_chunks, job.sources_changed = embedded, changed
        newer = await session.scalar(select(exists().where(
            IndexJob.project_id == job.project_id, IndexJob.status == "queued", IndexJob.id != job.id)))
        if job.attempts >= ctx.settings.cbg_index_max_attempts:
            job.status, job.finished_at = "failed", now
        elif newer:
            job.status, job.finished_at = "superseded", now
        else:
            job.status = "queued"
            job.run_after = now + timedelta(seconds=30 * 2 ** (job.attempts - 1))
        await session.commit()
        return job.status


async def run_pending(ctx: AppContext, embedder: Embedder, worker_id: str = "inline", *, limit: int = 100) -> int:
    """Claim and run due jobs until none are left (tests, the E2E hook, the worker)."""
    ran = 0
    while ran < limit:
        job_id = await claim(ctx, worker_id)
        if job_id is None:
            break
        await run_job(ctx, embedder, job_id)
        ran += 1
    return ran
