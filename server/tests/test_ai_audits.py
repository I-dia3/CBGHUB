"""Phase 04 background reviews (spec §2, §9.2): triggers, debounce/cooldown/caps,
entitlement deferral, sealed RLS results, head re-validation, memory, ack,
expiry, purge — offline (cassettes + fake embedder)."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import branch_core
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.ai import audits, indexer
from app.db.models import AiJob
from app.services import admin
from app.services.audit import Actor, RequestMeta
from tests.ai_helpers import MARA, NODE_CROSSING, S1, S1_PROSE, S2, ai, owner_rows, story, synced_indexed
from tests.conftest import APP_URL, make_client
from tests.helpers import get_user

STAFF = Actor(None, "cli:pytest", "super_admin")
KEEPER = "The lantern-keeper never came back."
PROSE1 = f"{S1_PROSE}\n\n{KEEPER}"
SENTINEL = "PANGOLIN-SENTINEL-AUDIT-8812"


async def _jobs(owner, project_id: str) -> list[tuple]:  # noqa: ANN001
    return [tuple(r) for r in await owner_rows(
        owner, "SELECT trigger, status, scope::text, run_after, results FROM ai_jobs WHERE project_id ="
               " CAST(:p AS uuid) ORDER BY created_at", p=project_id)]


async def setup(client, desktop_http, ctx, *, background: bool = True, email: str | None = None,  # noqa: ANN001, ANN201
                **story_kw):
    """First push (full index: never triggers), then "Background reviews" on."""
    data = story({S1: S1_PROSE}, statuses={S1: "completed"}, **story_kw)
    uid, d, sc = await synced_indexed(client, desktop_http, ctx, data, **({"email": email} if email else {}))
    if background:
        r = await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_background": True})
        assert r.status_code == 200 and r.json()["ai_background"] is True
    return uid, d, sc


async def fresh(desktop_http, d, sc) -> None:  # noqa: ANN001
    """The 15-minute device sync token after the test clock moved on."""
    assert (await d.refresh(desktop_http)).status_code == 200
    sc.token = d.access_token


async def push(ctx, sc, data: bytes) -> None:  # noqa: ANN001
    r = await sc.push(data)
    assert r.status_code == 201, r.text
    await indexer.run_pending(ctx, ctx.embedder)


# ---------------------------------------------------------------- triggers ---


async def test_auto_trigger_only_completed_scenes_and_opt_in(client, desktop_http, ctx, owner_engine, clock):
    _, _, sc = await setup(client, desktop_http, ctx)
    assert await _jobs(owner_engine, sc.project_id) == []  # the first full index never triggers
    # A drafting scene changed → nothing.
    await push(ctx, sc, story({S1: S1_PROSE, S2: "Rain on the stones."}, save="a", statuses={S1: "completed"}))
    assert await _jobs(owner_engine, sc.project_id) == []
    # A completed scene's prose changed → one auto review, debounced 15 minutes.
    await push(ctx, sc, story({S1: PROSE1}, save="b", statuses={S1: "completed"}))
    jobs = await _jobs(owner_engine, sc.project_id)
    assert [(t, s, json.loads(sc_)) for t, s, sc_, *_ in jobs] == [("auto", "queued", {"scene_ids": [S1]})]
    assert jobs[0][3] == clock.now() + timedelta(minutes=15)
    # Another qualifying push coalesces and restarts the quiet period.
    clock.advance(timedelta(minutes=10))
    await push(ctx, sc, story({S1: PROSE1 + " Again."}, save="c", statuses={S1: "completed"}))
    jobs = await _jobs(owner_engine, sc.project_id)
    assert len(jobs) == 1 and jobs[0][3] == clock.now() + timedelta(minutes=15)
    assert await audits.run_pending(ctx) == 0  # still quiet
    clock.advance(timedelta(minutes=15))
    assert await audits.run_pending(ctx) == 1
    jobs = await _jobs(owner_engine, sc.project_id)
    assert jobs[0][1] == "done" and jobs[0][4] == 2  # one Finding + one Story Architect summary


async def test_scene_becoming_completed_triggers(client, desktop_http, ctx, owner_engine):
    data = story({S1: PROSE1}, statuses={S1: "drafting"})
    _, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_background": True})
    await push(ctx, sc, story({S1: PROSE1}, save="done", statuses={S1: "completed"}))  # status only
    assert [j[0:2] for j in await _jobs(owner_engine, sc.project_id)] == [("auto", "queued")]


async def test_no_auto_review_without_opt_in(client, desktop_http, ctx, owner_engine):
    _, _, sc = await setup(client, desktop_http, ctx, background=False)
    await push(ctx, sc, story({S1: PROSE1}, save="b", statuses={S1: "completed"}))
    assert await _jobs(owner_engine, sc.project_id) == []


async def test_cooldown_and_daily_cap(client, desktop_http, ctx, owner_engine, clock):
    uid, d, sc = await setup(client, desktop_http, ctx)
    await push(ctx, sc, story({S1: PROSE1}, save="b", statuses={S1: "completed"}))
    clock.advance(timedelta(minutes=16))
    assert await audits.run_pending(ctx) == 1
    await fresh(desktop_http, d, sc)
    finished = clock.now()
    await push(ctx, sc, story({S1: PROSE1 + " More."}, save="c", statuses={S1: "completed"}))
    job = (await _jobs(owner_engine, sc.project_id))[-1]
    assert job[1] == "queued" and job[3] == finished + timedelta(hours=6)  # 1 auto run per project per 6 h
    # Daily cap: 6 auto runs per user per day → the next waits until midnight.
    async with owner_engine.begin() as c:
        await c.execute(text("DELETE FROM ai_jobs WHERE status = 'queued'"))
        for _ in range(5):
            await c.execute(text(
                "INSERT INTO ai_jobs (user_id, project_id, kind, trigger, target_revision, scope, lenses, status,"
                " run_after, created_at) VALUES (CAST(:u AS uuid), CAST(:p AS uuid), 'audit', 'auto', 1, '{}',"
                " '{gap}', 'done', :t, :t)"), {"u": uid, "p": sc.project_id, "t": clock.now()})
    await push(ctx, sc, story({S1: PROSE1 + " Most."}, save="d", statuses={S1: "completed"}))
    job = (await _jobs(owner_engine, sc.project_id))[-1]
    midnight = (clock.now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    assert job[1] == "queued" and job[3] >= midnight


async def test_manual_review_and_consult_cap(client, desktop_http, ctx, owner_engine, clock):
    uid, _, sc = await setup(client, desktop_http, ctx, background=False)  # manual needs no opt-in
    r = await ai(sc)("POST", "/audits", json={"project_id": sc.project_id, "scope": {"scene_ids": [S1]},
                                             "lenses": ["gap"]})
    assert r.status_code == 202 and r.json()["status"] == "queued"
    assert await audits.run_pending(ctx) == 1
    listed = (await ai(sc)("GET", f"/audits?project_id={sc.project_id}")).json()["items"]
    assert listed[0]["status"] == "done" and listed[0]["trigger"] == "manual" and set(listed[0]) == {
        "id", "trigger", "status", "target_revision", "results", "created_at", "finished_at"}
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE ai_usage SET requests = 30 WHERE feature = 'consult:background'"))
    r = await ai(sc)("POST", "/audits", json={"project_id": sc.project_id})
    assert r.status_code == 429 and r.json()["code"] == "fair_use_limited"


async def test_paused_frozen_locked_out_defer_without_upstream(client, desktop_http, ctx, owner_engine, clock):
    for action in ("pause", "freeze", "lockout"):
        uid, _, sc = await setup(client, desktop_http, ctx, email=f"{action}-{uuid.uuid4().hex[:6]}@example.com")
        await push(ctx, sc, story({S1: PROSE1}, save="b", statuses={S1: "completed"}))
        u = await get_user(ctx, uid)
        async with ctx.sessionmaker() as s:
            await admin.change_status(ctx, s, STAFF, user_id=u.id, action=action, reason="pytest staff reason",
                                      expected_version=u.version, meta=RequestMeta())
        before = len(ctx.llm.calls)
        clock.advance(timedelta(minutes=16))
        await audits.run_pending(ctx)
        assert len(ctx.llm.calls) == before  # nothing sent upstream
        job = (await _jobs(owner_engine, sc.project_id))[-1]
        assert job[1] == "deferred"


# ------------------------------------------------------------------ results ---


async def _reviewed(client, desktop_http, ctx, clock, **kw):  # noqa: ANN001, ANN201
    uid, d, sc = await setup(client, desktop_http, ctx, **kw)
    await push(ctx, sc, story({S1: PROSE1}, save="b", statuses={S1: "completed"}, **kw))
    clock.advance(timedelta(minutes=16))
    assert await audits.run_pending(ctx) == 1
    await fresh(desktop_http, d, sc)
    return uid, d, sc


async def test_pull_results_shapes_offsets_and_ack(client, desktop_http, ctx, clock):
    _, _, sc = await _reviewed(client, desktop_http, ctx, clock)
    body = (await ai(sc)("GET", f"/results?project_id={sc.project_id}")).json()
    kinds = {r["kind"]: r for r in body["results"]}
    assert set(kinds) == {"finding", "proposal"}
    f = kinds["finding"]["item"]
    assert f["certainty"] == "gap" and f["fingerprint"] == f"model:model|gap|character:{MARA}|manuscript_scene:{S1}"
    passage = next(x for x in f["sources"] if x["kind"] == "passage")
    assert branch_core.utf16_slice(PROSE1, passage["char_start"], passage["char_end"]) == KEEPER
    p = kinds["proposal"]["item"]
    assert (p["kind"], p["entity_type"], p["entity_id"], p["fields"][0]["field"]) == (
        "update", "plot_node", NODE_CROSSING, "actual_summary")
    assert p["feature"] == "manuscript_sync" and p["request_id"]
    # Pulled but not decided: delivered and offered again until acknowledged.
    again = (await ai(sc)("GET", f"/results?project_id={sc.project_id}")).json()["results"]
    assert len(again) == 2
    r = await ai(sc)("POST", "/results/ack", json={"ids": [kinds["finding"]["id"]], "outcome": "dismissed"})
    assert r.json() == {"updated": 1}
    r = await ai(sc)("POST", "/results/ack", json={"ids": [kinds["proposal"]["id"]], "outcome": "seen"})
    left = (await ai(sc)("GET", f"/results?project_id={sc.project_id}")).json()["results"]
    assert [x["kind"] for x in left] == ["proposal"]
    proj = (await sc.call("GET", f"/api/v1/sync/projects/{sc.project_id}")).json()
    assert proj["ai_results_pending"] == 1


async def test_head_revalidation_withdraws_stale_results(client, desktop_http, ctx, clock, owner_engine):
    _, _, sc = await _reviewed(client, desktop_http, ctx, clock)
    # The quoted sentence is edited away: the Finding no longer holds at the head.
    await push(ctx, sc, story({S1: S1_PROSE + "\n\nThe keeper returned at dawn."}, save="c", statuses={S1: "completed"}))
    kinds = [r["kind"] for r in (await ai(sc)("GET", f"/results?project_id={sc.project_id}")).json()["results"]]
    assert "finding" not in kinds
    rows = await owner_rows(owner_engine, "SELECT kind, status, payload_enc IS NULL FROM ai_results")
    assert ("finding", "superseded", True) in [tuple(r) for r in rows]


async def test_memory_honoured_at_delivery(client, desktop_http, ctx, clock):
    _, _, sc = await _reviewed(client, desktop_http, ctx, clock)
    fp = f"model:model|gap|character:{MARA}|manuscript_scene:{S1}"
    summary = branch_core.field_fingerprint(
        "plot_node", NODE_CROSSING, "actual_summary", json.dumps("Mara waits, shaking; the bridge holds, barely."))
    await push(ctx, sc, story({S1: PROSE1}, save="m", statuses={S1: "completed"},
                              memory={"rejected": [summary], "dismissed_findings": [{"fingerprint": fp, "evidence": "x"}]}))
    assert (await ai(sc)("GET", f"/results?project_id={sc.project_id}")).json()["results"] == []


async def test_results_sealed_rls_and_expiry(client, desktop_http, ctx, clock, owner_engine, app):
    uid, _, sc = await _reviewed(client, desktop_http, ctx, clock)
    rows = await owner_rows(owner_engine, "SELECT encode(payload_enc, 'escape'), fingerprint FROM ai_results")
    assert rows and all(KEEPER not in r[0] and "lantern" not in r[0].lower() for r in rows)  # sealed at rest
    eng = create_async_engine(APP_URL)
    try:
        async with eng.begin() as c:
            assert (await c.execute(text("SELECT count(*) FROM ai_results"))).scalar() == 0  # RLS: no setting
            await c.execute(text("SELECT set_config('cbg.user_id', :u, true)"), {"u": str(uuid.uuid4())})
            assert (await c.execute(text("SELECT count(*) FROM ai_results"))).scalar() == 0
    finally:
        await eng.dispose()
    async with make_client(app, "https://api.cbg.localhost", "https://cbg.localhost") as other:
        _, _, sc_b = await setup(other, desktop_http, ctx)
    assert (await ai(sc_b)("GET", f"/results?project_id={sc.project_id}")).status_code == 404
    clock.advance(timedelta(days=31))
    async with ctx.sessionmaker() as s:
        out = await audits.pull(ctx, s, uuid.UUID(uid), uuid.UUID(sc.project_id), None, 50)
    assert out["results"] == []
    statuses = {r[0] for r in await owner_rows(owner_engine, "SELECT status FROM ai_results")}
    assert statuses == {"expired"}


async def test_purges(client, desktop_http, ctx, clock, owner_engine):
    _, _, sc = await _reviewed(client, desktop_http, ctx, clock)

    async def count() -> int:
        return (await owner_rows(owner_engine, "SELECT count(*) FROM ai_results WHERE project_id = CAST(:p AS uuid)",
                                 p=sc.project_id))[0][0]

    assert await count() == 2
    await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_background": False})
    assert await count() == 0
    # ai_index off and project delete purge too.
    await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_background": True})
    r = await ai(sc)("POST", "/audits", json={"project_id": sc.project_id})
    assert r.status_code == 202
    await audits.run_pending(ctx)
    assert await count() > 0
    await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_index": False})
    assert await count() == 0
    r = await ai(sc)("POST", "/audits", json={"project_id": sc.project_id})
    assert r.status_code == 409 and r.json()["code"] == "ai_excluded"


async def test_never_mutates_and_no_plaintext(client, desktop_http, ctx, clock, owner_engine, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    _, d, sc = await setup(client, desktop_http, ctx)
    await push(ctx, sc, story({S1: f"{PROSE1}\n\n{SENTINEL} watched the river."}, save="b", statuses={S1: "completed"}))
    sql = ("SELECT (SELECT string_agg(path || encode(blob_hash, 'hex'), ',' ORDER BY path) FROM project_entries),"
           " (SELECT head_revision FROM projects WHERE id = CAST(:p AS uuid))")
    before = await owner_rows(owner_engine, sql, p=sc.project_id)
    clock.advance(timedelta(minutes=16))
    await audits.run_pending(ctx)
    await fresh(desktop_http, d, sc)
    assert (await ai(sc)("GET", f"/results?project_id={sc.project_id}")).status_code == 200
    assert await owner_rows(owner_engine, sql, p=sc.project_id) == before
    assert SENTINEL not in caplog.text
    for table in ("ai_jobs", "ai_results", "ai_usage"):
        dump = await owner_rows(owner_engine, f"SELECT CAST(t AS text) FROM {table} t")
        assert all(SENTINEL not in r[0] for r in dump), table


async def test_job_model_has_no_content_columns():
    cols = set(AiJob.__table__.columns.keys())
    assert not cols & {"text", "prompt", "prose", "content"}
