"""Phase 03 series RAG: row-level security, incremental indexing, cleanup and
retrieval quality, on real PostgreSQL + pgvector with the deterministic fake
embedder (spec §9.2)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.ai import indexer
from app.ai.canon import load_canon
from app.ai.embedder import FakeEmbedder
from app.ai.retriever import retrieve
from app.db.models import Project
from app.services import vault_ops
from app.services.audit import Actor
from tests.ai_helpers import (
    MARA,
    S1,
    S1_PROSE,
    S2,
    S3,
    U_B2_SCENE,
    U_S1,
    ai,
    index_snapshot,
    owner_rows,
    paragraphs,
    push_and_index,
    story,
    synced_indexed,
    universe,
    utf16_slice,
)
from tests.conftest import APP_URL

KEY_SCENE = "Mara hid the silver key beneath the lighthouse stairs before the storm."
PAYOFF = "Years later Tobin found the silver key beneath the lighthouse stairs, cold and green."


def big_prose() -> dict[str, str]:
    return {
        S1: paragraphs("Orchard", 8, 1) + "\n\n" + KEY_SCENE,
        S2: paragraphs("Harbour", 9, 3),
        S3: "😀 Dawn came grey. " + paragraphs("Tower", 7, 5),
    }


async def _count(owner, table: str, project_id: str) -> int:  # noqa: ANN001
    return (await owner_rows(owner, f"SELECT count(*) FROM {table} WHERE project_id = CAST(:p AS uuid)",
                             p=project_id))[0][0]


# -------------------------------------------------------------- migration ---


async def test_rls_enabled_and_no_text_columns(owner_engine):
    rows = await owner_rows(owner_engine, "SELECT relname, relrowsecurity FROM pg_class WHERE relname IN "
                                          "('rag_sources', 'rag_chunks')")
    assert dict(rows) == {"rag_sources": True, "rag_chunks": True}
    cols = {r[0] for r in await owner_rows(
        owner_engine, "SELECT column_name FROM information_schema.columns WHERE table_name = 'rag_chunks'")}
    assert "embedding" in cols and not cols & {"text", "content", "chunk_text", "tsv", "lexemes"}
    owner = await owner_rows(owner_engine, "SELECT tableowner FROM pg_tables WHERE tablename = 'rag_chunks'")
    assert owner[0][0] != "cbg_app"  # RLS applies to the app role


# --------------------------------------------------------------- isolation --


async def test_cross_user_isolation_query_and_rls(app, client, desktop_http, ctx, owner_engine):
    from tests.conftest import make_client

    data = story(big_prose())
    uid_a, _, sc_a = await synced_indexed(client, desktop_http, ctx, data)
    async with make_client(app, "https://api.cbg.localhost", "https://cbg.localhost") as other:
        uid_b, _, sc_b = await synced_indexed(other, desktop_http, ctx, data)  # identical manuscript

    # Query level: retrieval only ever returns the caller's own project; another user's id is a 404.
    r = await ai(sc_a)("POST", "/retrieve", json={"project_id": sc_a.project_id, "query": "silver key lighthouse"})
    assert r.status_code == 200 and r.json()["sources"]
    r = await ai(sc_a)("POST", "/retrieve", json={"project_id": sc_b.project_id, "query": "silver key"})
    assert r.status_code == 404
    r = await ai(sc_a)("GET", f"/index-status?project_id={sc_b.project_id}")
    assert r.status_code == 404

    # RLS level, as cbg_app: no setting → nothing; a user's setting → only that user's rows.
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(APP_URL)
    try:
        async with eng.begin() as c:
            assert (await c.execute(text("SELECT count(*) FROM rag_chunks"))).scalar() == 0
            assert (await c.execute(text("SELECT count(*) FROM rag_sources"))).scalar() == 0
        for uid in (uid_a, uid_b):
            async with eng.begin() as c:
                await c.execute(text("SELECT set_config('cbg.user_id', :u, true)"), {"u": uid})
                users = {r[0] for r in (await c.execute(text("SELECT DISTINCT user_id::text FROM rag_chunks"))).all()}
                assert users == {uid}
        # WITH CHECK: cannot write a row for someone else.
        async with eng.connect() as c:
            trans = await c.begin()
            await c.execute(text("SELECT set_config('cbg.user_id', :u, true)"), {"u": uid_a})
            with pytest.raises(DBAPIError):
                await c.execute(text(
                    "INSERT INTO rag_sources (project_id, source_key, model_id, user_id, kind, content_key,"
                    " indexed_revision, chunk_count, updated_at) VALUES (CAST(:p AS uuid), 'x', "
                    "'qwen3-embed-0.6b@1024', CAST(:u AS uuid), 'scene', '\x00', 1, 0, now())"),
                    {"p": sc_b.project_id, "u": uid_b})
            await trans.rollback()
        # After the transaction ends the setting is gone again (NULLIF guards the empty string).
        async with eng.connect() as c:
            await c.execute(text("SELECT set_config('cbg.user_id', :u, false)"), {"u": uid_a})
            await c.execute(text("RESET cbg.user_id"))
            assert (await c.execute(text("SELECT count(*) FROM rag_chunks"))).scalar() == 0
    finally:
        await eng.dispose()


# ----------------------------------------------------- incremental indexing --


async def test_incremental_indexing(client, desktop_http, ctx, owner_engine):
    emb: FakeEmbedder = ctx.embedder
    prose = big_prose()
    data = story(prose)
    _, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    pid = sc.project_id
    first = emb.texts
    chunks = await _count(owner_engine, "rag_chunks", pid)
    assert first == chunks > 3  # the first push indexes everything
    st = (await ai(sc)("GET", f"/index-status?project_id={pid}")).json()
    assert st == {"indexed_revision": 1, "head_revision": 1, "state": "up_to_date",
                  "sources": await _count(owner_engine, "rag_sources", pid), "chunks": chunks}

    # One scene edited → exactly that scene's chunks are re-embedded.
    prose2 = {**prose, S2: paragraphs("Harbour", 9, 3) + "\n\nA gull cried over the harbour wall."}
    before = emb.texts
    await push_and_index(ctx, sc, story(prose2, save="s2"))
    s2_chunks = (await owner_rows(owner_engine, "SELECT count(*) FROM rag_chunks WHERE project_id = CAST(:p AS uuid)"
                                                " AND source_key = :k", p=pid, k=f"scene:{S2}"))[0][0]
    assert emb.texts - before == s2_chunks
    job = (await owner_rows(owner_engine, "SELECT sources_changed, embedded_chunks FROM index_jobs WHERE project_id ="
                                          " CAST(:p AS uuid) AND status = 'done' ORDER BY target_revision DESC LIMIT 1",
                            p=pid))[0]
    assert tuple(job) == (1, s2_chunks)

    # One character edited → exactly one card re-embedded.
    before = emb.texts
    await push_and_index(ctx, sc, story(prose2, save="s3", char_patch={"description": "Keeper of the lighthouse key."}))
    assert emb.texts - before == 1

    # A scene removed → its chunks go.
    gone = dict(prose2)
    del gone[S3]
    data4 = story(gone, save="s4")
    from tests.ai_helpers import patch

    data4 = patch(data4, save="s4", files={f"manuscript/{S3}.txt": None})
    await push_and_index(ctx, sc, data4)
    assert (await owner_rows(owner_engine, "SELECT count(*) FROM rag_sources WHERE project_id = CAST(:p AS uuid) AND"
                                           " source_key = :k", p=pid, k=f"scene:{S3}"))[0][0] == 0

    # The incremental index equals a fresh full rebuild.
    incremental = await index_snapshot(owner_engine, pid)
    async with ctx.sessionmaker() as s:
        p = await s.get(Project, uuid.UUID(pid))
        await indexer.purge(ctx, s, p)
        await indexer.enqueue(ctx, s, p)
        await s.commit()
    await indexer.run_pending(ctx, emb)
    assert await index_snapshot(owner_engine, pid) == incremental


async def test_superseded_job_and_crash_resume(client, desktop_http, ctx, owner_engine, clock):
    from tests.ai_helpers import desktop_user

    _, _, sc = await desktop_user(client, desktop_http, ctx)
    prose = big_prose()
    assert (await sc.create(story(prose))).status_code == 201
    assert (await sc.push(story(prose))).status_code == 201
    assert (await sc.push(story({**prose, S2: "Changed."}, save="b"))).status_code == 201
    jobs = await owner_rows(owner_engine, "SELECT target_revision, status FROM index_jobs WHERE project_id ="
                                          " CAST(:p AS uuid) ORDER BY target_revision", p=sc.project_id)
    assert [tuple(j) for j in jobs] == [(1, "superseded"), (2, "queued")]  # newest revision supersedes

    class Crashy(FakeEmbedder):
        def __init__(self) -> None:
            super().__init__(ctx.embedder.model_id)
            self.left = 1

        async def embed_documents(self, texts):  # noqa: ANN001, ANN202
            if self.left == 0:
                raise ConnectionError("embedder died")
            self.left -= 1
            return await super().embed_documents(texts)

    crashy = Crashy()
    assert await indexer.run_pending(ctx, crashy) == 1
    row = (await owner_rows(owner_engine, "SELECT status, attempts, error_code FROM index_jobs WHERE project_id ="
                                          " CAST(:p AS uuid) AND target_revision = 2", p=sc.project_id))[0]
    assert tuple(row) == ("queued", 1, "ConnectionError")
    done_sources = await _count(owner_engine, "rag_sources", sc.project_id)
    assert done_sources == 1  # one source finished before the crash, atomically
    assert await indexer.run_pending(ctx, ctx.embedder) == 0  # backing off
    clock.advance(timedelta(seconds=31))
    resume = FakeEmbedder(ctx.embedder.model_id)
    assert await indexer.run_pending(ctx, resume) == 1
    total = await _count(owner_engine, "rag_chunks", sc.project_id)
    first_source_chunks = crashy.texts
    assert resume.texts == total - first_source_chunks  # the finished source was not redone
    status = (await ai(sc)("GET", f"/index-status?project_id={sc.project_id}")).json()
    assert status["state"] == "up_to_date" and status["indexed_revision"] == 2


async def test_job_fails_after_max_attempts(client, desktop_http, ctx, owner_engine, clock):
    from tests.ai_helpers import desktop_user

    _, d, sc = await desktop_user(client, desktop_http, ctx)
    assert (await sc.create(story())).status_code == 201
    assert (await sc.push(story())).status_code == 201

    class Dead(FakeEmbedder):
        async def embed_documents(self, texts):  # noqa: ANN001, ANN202
            raise ConnectionError("down")

    for _ in range(ctx.settings.cbg_index_max_attempts):
        clock.advance(timedelta(hours=2))
        await indexer.run_pending(ctx, Dead(ctx.embedder.model_id))
    row = (await owner_rows(owner_engine, "SELECT status, attempts FROM index_jobs WHERE project_id = CAST(:p AS uuid)",
                            p=sc.project_id))[0]
    await d.refresh(desktop_http)  # hours passed: a fresh 15-minute sync token
    sc.token = d.access_token
    assert tuple(row) == ("failed", ctx.settings.cbg_index_max_attempts)
    assert (await ai(sc)("GET", f"/index-status?project_id={sc.project_id}")).json()["state"] == "failed"


# ----------------------------------------------------------------- cleanup ---


async def test_soft_delete_purges_vectors_in_same_transaction(client, desktop_http, ctx, owner_engine):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(big_prose()))
    assert await _count(owner_engine, "rag_chunks", sc.project_id) > 0
    r = await sc.call("DELETE", f"/api/v1/sync/projects/{sc.project_id}", headers={"If-Match": str(sc.base)})
    assert r.status_code == 204
    assert await _count(owner_engine, "rag_chunks", sc.project_id) == 0
    assert await _count(owner_engine, "rag_sources", sc.project_id) == 0
    assert await indexer.run_pending(ctx, ctx.embedder) == 0


async def test_hard_purge_cascades(client, desktop_http, ctx, owner_engine, clock):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(big_prose()))
    # A vault GC purge deletes the project row; the FK cascade removes any vectors and jobs.
    async with owner_engine.begin() as c:
        await c.execute(text("DELETE FROM projects WHERE id = CAST(:p AS uuid)"), {"p": sc.project_id})
    for t in ("rag_chunks", "rag_sources", "index_jobs"):
        assert await _count(owner_engine, t, sc.project_id) == 0


async def test_gc_purge_after_soft_delete(client, desktop_http, ctx, owner_engine, clock):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(big_prose()))
    await sc.call("DELETE", f"/api/v1/sync/projects/{sc.project_id}", headers={"If-Match": str(sc.base)})
    clock.advance(timedelta(days=31))
    async with ctx.sessionmaker() as s:
        report = await vault_ops.gc_vault(ctx, s, actor=Actor.cli("pytest"))
    assert report.projects_purged == 1
    for t in ("rag_chunks", "rag_sources", "index_jobs"):
        assert await _count(owner_engine, t, sc.project_id) == 0


async def test_include_in_ai_toggle(client, desktop_http, ctx, owner_engine):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(big_prose()))
    proj = (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}")).json()
    assert proj["ai_index"] is True and proj["ai_state"] == "up_to_date"
    r = await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_index": False})
    assert r.status_code == 200 and r.json()["ai_index"] is False and r.json()["ai_state"] == "off"
    assert await _count(owner_engine, "rag_chunks", sc.project_id) == 0
    r = await ai(sc)("POST", "/retrieve", json={"project_id": sc.project_id, "query": "key"})
    assert r.status_code == 409 and r.json()["code"] == "ai_excluded"
    # A push while excluded queues nothing.
    await sc.push(story({S2: "Excluded edit."}, save="x"))
    assert await indexer.run_pending(ctx, ctx.embedder) == 0
    r = await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_index": True})
    assert r.json()["ai_state"] == "updating"
    await indexer.run_pending(ctx, ctx.embedder)
    assert await _count(owner_engine, "rag_chunks", sc.project_id) > 0
    assert (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}")).json()["ai_state"] == "up_to_date"


# --------------------------------------------------------------- retrieval ---


async def test_retrieval_ranks_and_offsets_are_utf16(client, desktop_http, ctx):
    prose = big_prose()
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(prose))
    r = await ai(sc)("POST", "/retrieve", json={"project_id": sc.project_id, "query": "silver key lighthouse stairs",
                                                "k": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    passages = [s for s in body["sources"] if s["kind"] == "passage"]
    assert passages[0]["scene_id"] == S1 and "silver key" in passages[0]["excerpt"]
    for p in passages:  # verbatim, and the UTF-16 offsets slice back to the same text in JavaScript terms
        assert utf16_slice(prose[p["scene_id"]], p["char_start"], p["char_end"]) == p["excerpt"]
    emoji = next(p for p in (await ai(sc)("POST", "/retrieve", json={
        "project_id": sc.project_id, "query": "Tower dawn grey", "k": 3})).json()["sources"] if p.get("scene_id") == S3)
    assert emoji["char_start"] == 0 and emoji["excerpt"].startswith("😀 Dawn")
    assert body["revision"] == 1 and body["index_lag"] == 0


async def test_cross_book_setup_and_payoff_in_order(client, desktop_http, ctx):
    data = universe(KEY_SCENE + "\n\n" + paragraphs("Orchard", 3), paragraphs("Harbour", 3, 4) + "\n\n" + PAYOFF)
    _, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    r = await ai(sc)("POST", "/retrieve", json={"project_id": sc.project_id, "query": "silver key lighthouse stairs",
                                                "kinds": ["passage"]})
    found = {s["scene_id"]: s for s in r.json()["sources"] if s["kind"] == "passage"}
    assert {U_S1, U_B2_SCENE} <= found.keys()
    assert found[U_S1]["book"] == 1 and found[U_B2_SCENE]["book"] == 2
    async with ctx.sessionmaker() as s:
        p = await s.get(Project, uuid.UUID(sc.project_id))
        canon = await load_canon(ctx, s, p)
        got = await retrieve(ctx, s, canon, ctx.embedder, "silver key lighthouse stairs", k=6)
    ordered = [x["scene_id"] for x in got.sources(ordered=True) if x["kind"] == "passage"]
    assert ordered.index(U_S1) < ordered.index(U_B2_SCENE)  # Book 1's setup before Book 2's payoff


async def test_anchor_always_included(client, desktop_http, ctx):
    prose = big_prose()
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(prose))
    async with ctx.sessionmaker() as s:
        p = await s.get(Project, uuid.UUID(sc.project_id))
        canon = await load_canon(ctx, s, p)
        got = await retrieve(ctx, s, canon, ctx.embedder, "silver key lighthouse", k=1,
                             anchor_scenes=[S3], anchor_records=[("character", MARA)])
    kinds = {(x["kind"], x.get("scene_id") or x.get("entity_id")) for x in got.sources()}
    assert ("passage", S3) in kinds and ("record", MARA) in kinds


async def test_stale_chunk_never_served(client, desktop_http, ctx, owner_engine):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE + "\n\n" + KEY_SCENE}))
    async with owner_engine.begin() as c:  # simulate an index that lags the head
        await c.execute(text("UPDATE rag_chunks SET text_sha256 = decode(repeat('ab', 32), 'hex') WHERE project_id ="
                             " CAST(:p AS uuid) AND source_key = :k"), {"p": sc.project_id, "k": f"scene:{S1}"})
    r = await ai(sc)("POST", "/retrieve", json={"project_id": sc.project_id, "query": "silver key lighthouse"})
    assert all(s.get("scene_id") != S1 for s in r.json()["sources"])
    queued = await owner_rows(owner_engine, "SELECT count(*) FROM index_jobs WHERE project_id = CAST(:p AS uuid) AND"
                                            " status = 'queued'", p=sc.project_id)
    assert queued[0][0] == 1  # a reindex was queued instead
