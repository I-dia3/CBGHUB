"""Background Showrunner reviews (Phase 04 §2).

* Auto: after an index job, a revision that made a scene ``completed``, changed
  a completed scene, or changed at least ``CBG_AUDIT_MIN_WORDS_CHANGED`` words of a
  drafting scene (Phase 13 Stage 1) queues a review — only for projects with "Include in AI" AND
  "Background reviews" on (D4-1) — debounced 15 min, ≤ 1 per project per 6 h,
  ≤ 6 auto runs per user per day (D4-2).
* Manual: ``POST /api/v1/ai/audits`` (counts against the consult cap).
* The worker runs the SAME Phase 03 pipeline as live requests (retrieval,
  persona, guard, memory), at most ``CBG_AUDIT_CONCURRENCY`` at once, after
  index jobs. Entitlement is evaluated at run time: not entitled → ``deferred``
  and nothing is sent upstream.
* Results are sealed with the user's vault key (RLS owner-only), pulled with
  ``GET /api/v1/ai/results`` (re-validated against the HEAD on every pull) and
  acknowledged with ``ack``. The server never writes into the synced project.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

import branch_core
from sqlalchemy import and_, delete, exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import contract, fairuse, prompts, sealed, service
from app.ai.canon import Canon, load_canon
from app.ai.guard import Dropped, _utf16_index, guard_wire
from app.ai.rls import as_user
from app.ai.upstream import UpstreamUnavailable
from app.api.ai_schemas import AnchorIn, AssistIn
from app.context import AppContext
from app.db.models import AiJob, AiResult, AppRegistry, AudioCache, Project, User
from app.domain.entitlement import evaluate
from app.errors import ApiError
from app.services import sync, vault

log = logging.getLogger("cbg.ai.audits")

MAX_ATTEMPTS = 3
MAX_SCENES = 60
MAX_SUBJECTS = 20
OUTCOMES = {"seen": "delivered", "accepted": "accepted", "rejected": "rejected", "dismissed": "dismissed",
            "intentional": "intentional"}


def _midnight_after(now: datetime) -> datetime:
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def _merge_scope(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    if a.get("project") or b.get("project"):
        return {"project": True}
    if a.get("scene_ids") is not None and b.get("scene_ids") is not None:
        return {"scene_ids": sorted(set(a["scene_ids"]) | set(b["scene_ids"]))}
    return {"project": True} if a != b else a


# --------------------------------------------------------------- scheduling ---


async def schedule(
    ctx: AppContext, session: AsyncSession, p: Project, *, trigger: str, scope: dict[str, Any],
    lenses: list[str] | None = None,
) -> AiJob | None:
    """Queue (or merge into) the project's pending review, in the caller's transaction."""
    s = ctx.settings
    now = ctx.clock.now()
    lenses = lenses or list(contract.LENSES)
    run_after = now
    if trigger == "auto":
        run_after = now + timedelta(seconds=s.cbg_audit_debounce_seconds)
        last = await session.scalar(
            select(func.max(AiJob.finished_at)).where(
                AiJob.project_id == p.id, AiJob.trigger == "auto", AiJob.status == "done")
        )
        if last is not None:
            run_after = max(run_after, last + timedelta(seconds=s.cbg_audit_cooldown_seconds))
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        ran_today = int(await session.scalar(
            select(func.count()).select_from(AiJob).where(
                AiJob.user_id == p.user_id, AiJob.trigger == "auto", AiJob.created_at >= today,
                AiJob.status.in_(("running", "done", "failed")))
        ) or 0)
        if ran_today >= s.cbg_audit_auto_per_day:
            run_after = max(run_after, _midnight_after(now))
    job = await session.scalar(
        select(AiJob).where(AiJob.project_id == p.id, AiJob.kind == "audit", AiJob.status == "queued")
        .with_for_update()
    )
    if job is not None:
        job.scope = _merge_scope(job.scope, scope)
        job.lenses = sorted(set(job.lenses) | set(lenses))
        job.target_revision = max(job.target_revision, p.head_revision)
        if trigger == "manual":
            job.trigger, job.run_after = "manual", now
        elif job.trigger == "auto":
            job.run_after = run_after  # debounce: each qualifying push restarts the quiet period
    else:
        job = AiJob(
            id=uuid.uuid4(), user_id=p.user_id, project_id=p.id, kind="audit", trigger=trigger,
            target_revision=p.head_revision, scope=scope, lenses=lenses, status="queued", attempts=0,
            run_after=run_after, results=0, created_at=now,
        )
        session.add(job)
    await session.flush()
    return job


async def on_indexed(ctx: AppContext, project_id: uuid.UUID, scene_ids: set[str]) -> None:
    """Called by the indexer with the scenes that qualify: completed and changed, or drafting with enough
    words changed."""
    if not scene_ids:
        return
    async with ctx.sessionmaker() as session:
        p = await session.scalar(select(Project).where(Project.id == project_id).with_for_update())
        if p is None or p.status != "active" or not p.ai_index or not p.ai_background:
            return
        await schedule(ctx, session, p, trigger="auto", scope={"scene_ids": sorted(scene_ids)})
        await session.commit()


async def request_review(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, body: Any) -> AiJob:
    """Manual "Review in the background" (counts against the consult cap)."""
    p = await sync.get_project(session, user_id, body.project_id, lock=True)
    if not p.ai_index:
        raise ApiError(409, "ai_excluded", "This project isn't included in AI. Turn on “Include in AI” to use it.")
    if not ctx.settings.cbg_audits_enabled:
        raise service.unavailable()
    await fairuse.admit(ctx, user_id, generation=False, consult=True)
    if body.scope == "project":
        scope: dict[str, Any] = {"project": True}
    elif body.scope.scene_ids:
        scope = {"scene_ids": sorted(set(body.scope.scene_ids))}
    elif body.scope.chapter_id:
        scope = {"chapter_id": body.scope.chapter_id}
    elif body.scope.story_id:
        scope = {"story_id": body.scope.story_id}
    else:
        scope = {"project": True}
    job = await schedule(ctx, session, p, trigger="manual", scope=scope, lenses=list(body.lenses or contract.LENSES))
    assert job is not None
    await session.commit()
    await fairuse.record_usage(ctx, user_id, "consult:background")
    return job


# ------------------------------------------------------------------ worker ---


async def claim(ctx: AppContext, worker_id: str) -> uuid.UUID | None:
    now = ctx.clock.now()
    stale = now - timedelta(seconds=ctx.settings.cbg_index_lease_seconds)
    async with ctx.sessionmaker() as session:
        # Serialise claims so the global concurrency cap holds across workers.
        await session.execute(text("SELECT pg_advisory_xact_lock(470401)"))
        running = int(await session.scalar(
            select(func.count()).select_from(AiJob).where(AiJob.status == "running", AiJob.locked_at >= stale)
        ) or 0)
        if running >= ctx.settings.cbg_audit_concurrency:
            return None
        job = await session.scalar(
            select(AiJob)
            .where(or_(and_(AiJob.status == "queued", AiJob.run_after <= now),
                       and_(AiJob.status == "running", AiJob.locked_at < stale)))
            .order_by(AiJob.run_after)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        job.status, job.locked_by, job.locked_at, job.attempts = "running", worker_id, now, job.attempts + 1
        await session.commit()
        return job.id


def _scope_scenes(canon: Canon, scope: dict[str, Any]) -> list[str]:
    if scope.get("project"):
        ids = list(canon.scenes)
    elif scope.get("scene_ids") is not None:
        ids = [s for s in scope["scene_ids"] if s in canon.scenes]
    elif scope.get("chapter_id"):
        ids = [s for s, sc in canon.scenes.items() if sc.chapter_id == scope["chapter_id"]]
    elif scope.get("story_id"):
        ids = [s for s, sc in canon.scenes.items() if sc.story_id == scope["story_id"]]
    else:
        ids = []
    return sorted(ids, key=lambda s: canon.scenes[s].order)[:MAX_SCENES]


async def _subjects(session: AsyncSession, canon: Canon, scene_ids: list[str]) -> list[tuple[str, str]]:
    """Records the scenes touch: plot node links, then characters named in the prose."""
    out: list[tuple[str, str]] = []

    def add(et: str, eid: Any) -> None:
        if isinstance(eid, str) and canon.in_scope(et, eid) and (et, eid) not in out:
            out.append((et, eid))

    characters = [r for (et, _), r in canon.records.items() if et == "character"]
    for sid in scene_ids:
        row = canon.record("manuscript_scene", sid)
        node = canon.record("plot_node", str(row.data.get("plot_node_id"))) if row else None
        if node:
            add("plot_node", node.key)
            for k in ("character_ids", "event_ids"):
                for eid in node.data.get(k) or []:
                    add("character" if k == "character_ids" else "event", eid)
            add("location", node.data.get("location_id"))
        prose = branch_core.branch_normalize(json.dumps(await canon.prose(session, sid) or ""))
        words = f" {prose} "
        for c in characters:
            n = branch_core.branch_normalize(json.dumps(c.name))
            if n and f" {n} " in words:
                add("character", c.key)
    return out[:MAX_SUBJECTS]


async def _known_fingerprints(session: AsyncSession, project_id: uuid.UUID) -> set[str]:
    rows = await session.scalars(select(AiResult.fingerprint).where(
        AiResult.project_id == project_id, AiResult.status.in_(("pending", "delivered"))))
    return set(rows.all())


def _proposal_fingerprint(p: dict[str, Any]) -> str:
    fps = []
    for f in p.get("fields") or []:
        value = f.get("values") if f.get("values") else f.get("value")
        fps.append(branch_core.field_fingerprint(p["entity_type"], p.get("entity_id"), f["field"], json.dumps(value)))
    return "|".join(sorted(fps)) or "proposal"


async def run_job(ctx: AppContext, job_id: uuid.UUID) -> str:
    now = ctx.clock.now
    s = ctx.settings
    async with ctx.sessionmaker() as session:
        job = await session.get(AiJob, job_id)
        assert job is not None

        async def finish(status: str, *, error: str | None = None, results: int = 0) -> str:
            job.status, job.finished_at, job.locked_by, job.error_code, job.results = (
                status, now(), None, error, results)
            await session.commit()
            log.info("background review finished", extra={"cbg": {
                "job_id": str(job.id), "project_id": str(job.project_id), "status": status, "results": results}})
            return status

        p = await session.get(Project, job.project_id)
        if p is None or p.status != "active" or not p.ai_index or (job.trigger == "auto" and not p.ai_background):
            return await finish("superseded")
        user = await session.get(User, p.user_id)
        app = await session.get(AppRegistry, "branch")
        ent = evaluate(user, None, app, now(), past_due_grace=ctx.past_due_grace) if user else None
        if (not s.cbg_ai_enabled or not s.cbg_audits_enabled or (app is not None and not app.ai_enabled)
                or ent is None or not ent.entitled):
            return await finish("deferred", error=(ent.code if ent and not ent.entitled else "disabled"))
        user_id, project_id = p.user_id, p.id
        dropped = Dropped()
        try:
            canon = await load_canon(ctx, session, p)
            scenes = _scope_scenes(canon, job.scope)
            subjects = await _subjects(session, canon, scenes)
            brief = prompts.brief_from_profile(canon.profile)
            lenses = [lens for lens in job.lenses if lens in contract.LENSES]
            findings, _, tin, tout = await service.consult_core(
                ctx, session, canon, lenses, subjects, brief, None, dropped)
            await fairuse.record_usage(ctx, user_id, "audit:continuity_showrunner", input_tokens=tin,
                                       output_tokens=tout, dropped=dropped.total())
            # Story Architect: plot nodes whose linked scenes are all written (drafting or completed; Phase 13
            # Stage 1 lifted the completed-only rule). A summary is a proposal either way.
            proposals: list[dict[str, Any]] = []
            nodes = {str(r.data.get("plot_node_id")) for sid in scenes
                     if (r := canon.record("manuscript_scene", sid)) and r.data.get("plot_node_id")}
            for node_id in sorted(nodes):
                linked = [r for (et, _), r in canon.records.items()
                          if et == "manuscript_scene" and r.data.get("plot_node_id") == node_id]
                if not linked or any(r.data.get("status") in (None, "planned") for r in linked):
                    continue
                body = AssistIn(feature="manuscript_sync", intent="summary", project_id=project_id,
                                anchor=AnchorIn(plot_node_id=node_id))
                d2 = Dropped()
                result, _, used = await service.assist_core(ctx, session, prompts.ARCHITECT, canon, body, brief, d2,
                                                            background=True)
                await fairuse.record_usage(ctx, user_id, "audit:story_architect", input_tokens=used.input_tokens,
                                           output_tokens=used.output_tokens, dropped=d2.total())
                proposals += [x for x in result["proposals"]
                              if x["kind"] == "update" and x["entity_type"] == "plot_node" and x["entity_id"] == node_id]
        except UpstreamUnavailable:
            await session.rollback()
            await fairuse.record_usage(ctx, user_id, "audit:continuity_showrunner", errors=1)
            job = await session.get(AiJob, job_id, populate_existing=True)
            assert job is not None
            if job.attempts >= MAX_ATTEMPTS:
                return await finish("failed", error="upstream")
            job.status, job.locked_by, job.error_code = "queued", None, "upstream"
            job.run_after = now() + timedelta(minutes=10 * job.attempts)
            await session.commit()
            return "queued"

        # Seal and store what is new.
        await as_user(session, user_id)
        known = await _known_fingerprints(session, project_id)
        key_id, dek = await vault.vault_key(ctx, session, user_id)
        expires = now() + timedelta(days=s.cbg_audit_result_days)
        stored = 0
        items = [("finding", f["fingerprint"], f["evidence"], f) for f in findings]
        items += [("proposal", _proposal_fingerprint(x), None,
                   {**x, "request_id": str(job.id), "feature": "manuscript_sync"}) for x in proposals]
        for kind, fp, evidence, item in items:
            if fp in known:
                continue
            known.add(fp)
            rid = uuid.uuid4()
            payload = json.dumps(item, ensure_ascii=False).encode()
            session.add(AiResult(
                id=rid, user_id=user_id, project_id=project_id, job_id=job.id, kind=kind, revision=canon.revision,
                fingerprint=fp, evidence=evidence, vault_key_id=key_id, status="pending", created_at=now(),
                expires_at=expires,
                payload_enc=sealed.seal(sealed.RESULT, dek, key_id, sealed.result_aad(user_id, project_id, rid), payload),
            ))
            stored += 1
        return await finish("done", results=stored)


async def run_pending(ctx: AppContext, worker_id: str = "inline", *, limit: int = 20) -> int:
    ran = 0
    while ran < limit:
        job_id = await claim(ctx, worker_id)
        if job_id is None:
            break
        await run_job(ctx, job_id)
        ran += 1
    return ran


# ---------------------------------------------------------------- delivery ---


async def _revalidate(session: AsyncSession, canon: Canon, kind: str, item: dict[str, Any]) -> dict[str, Any] | None:
    """The item as it stands against the HEAD, or None when it no longer holds."""
    if kind == "proposal":
        wire = {"message": None, "questions": [], "ideas": [], "proposals": [
            {k: item.get(k) for k in ("kind", "entity_type", "entity_id", "fields", "records", "idea_text",
                                      "idea_type", "rationale", "cites")}]}
        kept = guard_wire(wire, canon, canon.rejected, Dropped())["proposals"]
        return {**kept[0], "request_id": item.get("request_id"), "feature": item.get("feature")} if kept else None
    dismissed = {m.get("fingerprint") for m in canon.dismissed}
    intentional = {(m.get("fingerprint"), m.get("evidence")) for m in canon.intentional}
    if item["fingerprint"] in dismissed or (item["fingerprint"], item["evidence"]) in intentional:
        return None
    for sub in item.get("subjects", []):
        if not canon.in_scope(sub["entity_type"], sub["entity_id"]):
            return None
    sources = []
    for src in item.get("sources", []):
        if src.get("kind") != "passage":
            sources.append(src)
            continue
        prose = await canon.prose(session, src["scene_id"])
        if prose is None or not branch_core.contains_verbatim(prose, src["excerpt"]):
            return None
        start = _utf16_index(prose, src["excerpt"])
        sources.append({**src, "char_start": start, "char_end": start + branch_core.utf16_len(src["excerpt"])})
    return {**item, "sources": sources}


async def _housekeep(session: AsyncSession, user_id: uuid.UUID, now: datetime, keep_days: int) -> None:
    await session.execute(update(AiResult).where(
        AiResult.user_id == user_id, AiResult.status.in_(("pending", "delivered")), AiResult.expires_at <= now,
    ).values(status="expired", payload_enc=None))
    await session.execute(update(AiResult).where(
        AiResult.user_id == user_id, AiResult.decided_at.is_not(None),
        AiResult.decided_at <= now - timedelta(days=keep_days), AiResult.payload_enc.is_not(None),
    ).values(payload_enc=None))


async def pull(
    ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, project_id: uuid.UUID, after: uuid.UUID | None,
    limit: int,
) -> dict[str, Any]:
    p = await sync.get_project(session, user_id, project_id)
    now = ctx.clock.now()
    await as_user(session, user_id)
    await _housekeep(session, user_id, now, ctx.settings.cbg_audit_decided_keep_days)
    stmt = select(AiResult).where(AiResult.project_id == p.id, AiResult.status.in_(("pending", "delivered")))
    if after is not None:
        cursor = await session.get(AiResult, after)
        if cursor is not None:
            stmt = stmt.where(or_(AiResult.created_at > cursor.created_at,
                                  and_(AiResult.created_at == cursor.created_at, AiResult.id > cursor.id)))
    rows = (await session.scalars(stmt.order_by(AiResult.created_at, AiResult.id).limit(limit))).all()
    canon = await load_canon(ctx, session, p) if rows else None
    deks: dict[int, bytes] = {}
    out = []
    for r in rows:
        assert canon is not None and r.payload_enc is not None
        if r.vault_key_id not in deks:
            deks[r.vault_key_id] = await vault.vault_key_by_id(ctx, session, user_id, r.vault_key_id)
        item = json.loads(sealed.open_sealed(sealed.RESULT, deks[r.vault_key_id],
                                             sealed.result_aad(user_id, p.id, r.id), r.payload_enc))
        fresh = await _revalidate(session, canon, r.kind, item)
        if fresh is None:
            r.status, r.payload_enc = "superseded", None  # stale: withdrawn, never shown
            continue
        if r.status == "pending":
            r.status, r.delivered_at = "delivered", now
        out.append({"id": r.id, "kind": r.kind, "job_id": r.job_id, "revision": r.revision,
                    "created_at": r.created_at, "item": fresh})
    await session.commit()
    return {"results": out, "next": out[-1]["id"] if len(rows) == limit and out else None,
            "revision": p.head_revision}


async def ack(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, ids: list[uuid.UUID], outcome: str) -> int:
    now = ctx.clock.now()
    await as_user(session, user_id)
    values: dict[str, Any] = {"status": OUTCOMES[outcome]}
    if outcome == "seen":
        values["delivered_at"] = now
    else:
        values["decided_at"] = now
    res = await session.execute(update(AiResult).where(
        AiResult.user_id == user_id, AiResult.id.in_(ids), AiResult.status.in_(("pending", "delivered")),
    ).values(**values))
    await session.commit()
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


async def jobs(session: AsyncSession, user_id: uuid.UUID, project_id: uuid.UUID) -> list[AiJob]:
    p = await sync.get_project(session, user_id, project_id)
    return list((await session.scalars(
        select(AiJob).where(AiJob.project_id == p.id).order_by(AiJob.created_at.desc()).limit(20))).all())


async def pending_count(session: AsyncSession, p: Project) -> int:
    await as_user(session, p.user_id)
    return int(await session.scalar(select(func.count()).select_from(AiResult).where(
        AiResult.project_id == p.id, AiResult.status.in_(("pending", "delivered")))) or 0)


# ------------------------------------------------------------------- purge ---


async def purge(ctx: AppContext, session: AsyncSession, p: Project, *, audio: bool = True) -> None:
    """Delete the project's background results (and cached audio) in the caller's transaction."""
    now = ctx.clock.now()
    await as_user(session, p.user_id)
    await session.execute(delete(AiResult).where(AiResult.project_id == p.id))
    await session.execute(update(AiJob).where(AiJob.project_id == p.id, AiJob.status.in_(("queued", "running")))
                          .values(status="superseded", finished_at=now, locked_by=None))
    if audio:
        keys = (await session.scalars(select(AudioCache.object_key).where(AudioCache.project_id == p.id))).all()
        await session.execute(delete(AudioCache).where(AudioCache.project_id == p.id))
        for k in keys:
            await ctx.blob_store.delete(k)


async def any_running(session: AsyncSession, project_id: uuid.UUID) -> bool:
    return bool(await session.scalar(select(exists().where(
        AiJob.project_id == project_id, AiJob.status.in_(("queued", "running"))))))


async def housekeeping(ctx: AppContext) -> int:
    """Expire stale results, drop decided payloads and old cached audio, user by user (RLS)."""
    from app.ai import speech  # local: speech imports the service layer too

    now = ctx.clock.now()
    async with ctx.sessionmaker() as session:
        users = (await session.scalars(select(User.id))).all()
    for uid in users:
        async with ctx.sessionmaker() as session:
            await as_user(session, uid)
            await _housekeep(session, uid, now, ctx.settings.cbg_audit_decided_keep_days)
            await speech._evict(ctx, session, uid)
            await session.commit()
    return len(users)
