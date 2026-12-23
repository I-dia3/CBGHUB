"""Retrieval (spec §3.6): exact cosine KNN within the caller's project (filter +
RLS), MMR diversity, a per-source cap, anchors always included, a token
budget, and excerpts re-read from the encrypted head and verified against the
stored SHA-256 — a stale chunk is never served (it is dropped and a reindex
queued instead).
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Any

import branch_core
from sqlalchemy import delete, exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import contract, indexer
from app.ai.canon import Canon, Rec, card_entity_type, render_card
from app.ai.embedder import Embedder, to_pgvector
from app.ai.rls import as_user
from app.context import AppContext
from app.db.models import IndexJob, Project, RagChunk, RagSource

MMR_LAMBDA = 0.7
PER_SCENE_CAP = 3
RELEVANCE_FLOOR = 0.05

_KNN = text(
    """
    SELECT c.source_key, c.chunk_index, c.char_start, c.char_end, c.text_sha256, c.token_estimate,
           s.kind, s.story_id, s.chapter_id, s.scene_id, s.table_name, s.record_key,
           1 - (c.embedding <=> CAST(CAST(:q AS text) AS halfvec)) AS score,
           CAST(c.embedding AS text) AS emb
    FROM rag_chunks c
    JOIN rag_sources s ON s.project_id = c.project_id AND s.source_key = c.source_key AND s.model_id = c.model_id
    WHERE c.user_id = :u AND c.project_id = :p AND c.model_id = :m
    ORDER BY c.embedding <=> CAST(CAST(:q AS text) AS halfvec)
    LIMIT :n
    """
)
_SCENE_CHUNKS = text(
    """
    SELECT c.source_key, c.chunk_index, c.char_start, c.char_end, c.text_sha256, c.token_estimate,
           s.kind, s.story_id, s.chapter_id, s.scene_id, s.table_name, s.record_key,
           1 - (c.embedding <=> CAST(CAST(:q AS text) AS halfvec)) AS score,
           CAST(c.embedding AS text) AS emb
    FROM rag_chunks c
    JOIN rag_sources s ON s.project_id = c.project_id AND s.source_key = c.source_key AND s.model_id = c.model_id
    WHERE c.user_id = :u AND c.project_id = :p AND c.model_id = :m AND c.source_key = :k
    ORDER BY c.chunk_index
    """
)


@dataclass
class Hit:
    source_key: str
    chunk_index: int
    char_start: int
    char_end: int
    text_sha256: bytes
    tokens: int
    kind: str
    story_id: str | None
    chapter_id: str | None
    scene_id: str | None
    table_name: str | None
    record_key: str | None
    score: float
    vec: list[float]
    anchor: bool = False

    @classmethod
    def of(cls, row: Any) -> Hit:
        vec = [float(x) for x in row.emb.strip("[]").split(",")] if row.emb else []
        return cls(row.source_key, row.chunk_index, row.char_start, row.char_end, bytes(row.text_sha256),
                   row.token_estimate, row.kind, row.story_id, row.chapter_id, row.scene_id, row.table_name,
                   row.record_key, float(row.score), vec)


@dataclass
class Passage:
    scene_id: str
    chapter_id: str | None
    story_id: str | None
    char_start: int
    char_end: int
    excerpt: str
    score: float
    order: tuple[int, int, int, int]
    title: str
    book: int


@dataclass
class RecordHit:
    rec: Rec
    score: float
    card: str


@dataclass
class Retrieval:
    passages: list[Passage] = field(default_factory=list)
    records: list[RecordHit] = field(default_factory=list)
    stale: int = 0

    def sources(self, *, ordered: bool = False) -> list[dict[str, Any]]:
        ps = sorted(self.passages, key=lambda x: x.order) if ordered else self.passages
        out: list[dict[str, Any]] = [
            {"kind": "passage", "story_id": x.story_id, "chapter_id": x.chapter_id, "scene_id": x.scene_id,
             "excerpt": x.excerpt, "char_start": x.char_start, "char_end": x.char_end, "score": round(x.score, 4),
             "book": x.book or None}
            for x in ps
        ]
        out += [
            {"kind": "record", "story_id": r.rec.story_id, "ref": r.rec.ref, "entity_type": r.rec.entity_type,
             "entity_id": r.rec.key, "score": round(r.score, 4)}
            for r in self.records
        ]
        return out


def _cos(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    return sum(x * y for x, y in zip(a, b, strict=False))


def mmr(cands: list[Hit], k: int, *, lam: float = MMR_LAMBDA, cap: int = PER_SCENE_CAP) -> list[Hit]:
    chosen: list[Hit] = []
    per: dict[str, int] = {}
    # Relevance floor: an unrelated item must never win a slot just by being dissimilar.
    top = max((h.score for h in cands), default=0.0)
    pool = [h for h in cands if h.score >= max(RELEVANCE_FLOOR, 0.3 * top)]
    while pool and len(chosen) < k:
        best, best_val = None, -math.inf
        for h in pool:
            limit = cap if h.kind == "scene" else 1
            if per.get(h.source_key, 0) >= limit:
                continue
            redundancy = max((_cos(h.vec, c.vec) for c in chosen), default=0.0)
            val = lam * h.score - (1 - lam) * redundancy
            if val > best_val:
                best, best_val = h, val
        if best is None:
            break
        chosen.append(best)
        per[best.source_key] = per.get(best.source_key, 0) + 1
        pool.remove(best)
    return chosen


def _referenced_shared(canon: Canon, rec: Rec) -> list[Rec]:
    """Shared-canon records an anchor references (universes): ids in *_id / *_ids fields."""
    out: list[Rec] = []
    shared = set(contract.contract()["shared_table_of"].values())
    ids: list[str] = []
    for k, v in rec.data.items():
        if k.endswith("_id") and isinstance(v, str):
            ids.append(v)
        elif k.endswith("_ids") and isinstance(v, list):
            ids.extend(x for x in v if isinstance(x, str))
    for (_, key), r in canon.records.items():
        if key in ids and r.table in shared:
            out.append(r)
    return out


async def retrieve(
    ctx: AppContext,
    session: AsyncSession,
    canon: Canon,
    embedder: Embedder,
    query: str,
    *,
    k: int = 8,
    budget_tokens: int = 6000,
    anchor_records: list[tuple[str, str]] | None = None,
    anchor_scenes: list[str] | None = None,
    full_anchor_scenes: bool = False,
    kinds: tuple[str, ...] = ("passage", "record"),
) -> Retrieval:
    q = to_pgvector(await embedder.embed_query(query))
    params = {"q": q, "u": canon.user_id, "p": canon.project_id, "m": embedder.model_id}
    await as_user(session, canon.user_id)
    cands = [Hit.of(r) for r in (await session.execute(_KNN, {**params, "n": max(4 * k, 8)})).all()]
    if "passage" not in kinds:
        cands = [h for h in cands if h.kind != "scene"]
    if "record" not in kinds:
        cands = [h for h in cands if h.kind != "record"]
    picked = mmr(cands, k)

    # Anchors are always included.
    for sid in anchor_scenes or []:
        if sid not in canon.scenes:
            continue
        rows = [Hit.of(r) for r in (await session.execute(_SCENE_CHUNKS, {**params, "k": f"scene:{sid}"})).all()]
        rows = rows if full_anchor_scenes else sorted(rows, key=lambda h: -h.score)[:1]
        for h in rows:
            h.anchor = True
            if not any(x.source_key == h.source_key and x.chunk_index == h.chunk_index for x in picked):
                picked.append(h)

    out = Retrieval()
    seen_records: set[tuple[str, str]] = set()
    for et, eid in anchor_records or []:
        rec = canon.record(et, eid)
        if rec is None:
            continue
        for r in [rec, *_referenced_shared(canon, rec)]:
            if (r.entity_type, r.key) not in seen_records:
                seen_records.add((r.entity_type, r.key))
                out.records.append(RecordHit(r, 1.0, render_card(canon, r)))

    used = 0
    stale_scenes: set[str] = set()
    for h in sorted(picked, key=lambda x: (not x.anchor, -x.score)):
        if h.kind == "record":
            # Phase 14 Stage 3: through canon, so Powers and a book's own items and factions are served too
            et = card_entity_type(h.table_name or "")
            rec = canon.record(et, h.record_key or "") if et else None
            if rec is None or (rec.entity_type, rec.key) in seen_records:
                continue
            seen_records.add((rec.entity_type, rec.key))
            out.records.append(RecordHit(rec, h.score, render_card(canon, rec)))
            continue
        scene = canon.scenes.get(h.scene_id or "")
        if scene is None:
            out.stale += 1
            continue
        if used + h.tokens > budget_tokens and not h.anchor:
            continue
        prose = await canon.prose(session, scene.id)
        excerpt = branch_core.utf16_slice(prose or "", h.char_start, h.char_end)
        if hashlib.sha256(excerpt.encode("utf-8")).digest() != h.text_sha256:
            out.stale += 1  # the index lags the head: never serve stale text
            stale_scenes.add(scene.id)
            continue
        used += h.tokens
        out.passages.append(Passage(
            scene.id, scene.chapter_id, scene.story_id, h.char_start, h.char_end, excerpt, h.score,
            (*scene.order, h.char_start), scene.title, canon.book_number(scene.story_id),
        ))
    if stale_scenes:
        await _queue_reindex(ctx, canon, stale_scenes)
    return out


async def _queue_reindex(ctx: AppContext, canon: Canon, scenes: set[str]) -> None:
    """Forget the stale sources (so they are re-embedded) and queue a reindex."""
    async with ctx.sessionmaker() as s:
        p = await s.get(Project, canon.project_id, with_for_update=True)
        if p is None or p.status != "active" or not p.ai_index:
            return
        keys = [f"scene:{x}" for x in scenes]
        await as_user(s, p.user_id)
        await s.execute(delete(RagChunk).where(RagChunk.project_id == p.id, RagChunk.source_key.in_(keys)))
        await s.execute(delete(RagSource).where(RagSource.project_id == p.id, RagSource.source_key.in_(keys)))
        pending = await s.scalar(select(exists().where(
            IndexJob.project_id == p.id, IndexJob.status.in_(("queued", "running")))))
        if not pending:
            await indexer.enqueue(ctx, s, p)
        await s.commit()
