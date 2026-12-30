"""Phase 03 AI gateway (spec §9.2): entitlement matrix, output guard, writer
profile, never-mutates, OpenAI-compatible tier, fair use, upstream failures and
privacy — all offline (cassettes + fake embedder + socket guard)."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path

import branch_core
import httpx
import pytest
from sqlalchemy import text

from app.ai import contract, fairuse
from app.ai.upstream import LlmUpstream
from app.errors import ApiError
from app.services import admin
from app.services.audit import Actor, RequestMeta
from tests.ai_helpers import (
    MARA,
    NODE_CROSSING,
    S1,
    S1_PROSE,
    S2,
    TOBIN,
    WORLD,
    ai,
    owner_rows,
    story,
    synced_indexed,
)
from tests.conftest import ADMIN, API, make_client, make_settings
from tests.helpers import csrf, get_user, make_staff, staff_login

STAFF = Actor(None, "cli:pytest", "super_admin")
REASON = "pytest staff action reason"
SENTINEL = "QUOKKA-SENTINEL-PROSE-5150"


def assist_body(project_id: str, **kw) -> dict:  # noqa: ANN003
    return {"feature": "ask", "intent": "ask", "project_id": project_id, **kw}


def wire_rf() -> dict:
    return {"type": "json_schema", "json_schema": {"name": "x", "schema": contract.wire_schema()}}


# ------------------------------------------------------- entitlement matrix ---

ENDPOINTS = ("assist", "consult", "retrieve", "status", "models", "chat")


async def _hit(sc, project_id: str) -> dict[str, httpx.Response]:  # noqa: ANN001
    call = ai(sc)
    return {
        "assist": await call("POST", "/assist", json=assist_body(project_id)),
        "consult": await call("POST", "/consult", json={"project_id": project_id, "lens": "gap"}),
        "retrieve": await call("POST", "/retrieve", json={"project_id": project_id, "query": "bridge"}),
        "status": await call("GET", f"/index-status?project_id={project_id}"),
        "models": await call("GET", "/openai/v1/models"),
        "chat": await call("POST", "/openai/v1/chat/completions", json={
            "model": "cbg-standard", "messages": [{"role": "user", "content": "hi"}], "response_format": wire_rf()}),
    }


@pytest.mark.parametrize(
    ("state", "gen", "read", "code"),
    [
        ("entitled", 200, 200, None),
        ("pause", 403, 200, "paused"),
        ("canceled", 403, 200, "paused"),
        ("freeze", 401, 401, None),  # session epoch bump kills the sync token (Phase 02 behaviour)
        ("lockout", 401, 401, None),
        ("revoke", 403, 403, "device_revoked"),
        ("app_disabled", 403, 403, "app_disabled"),
        ("app_ai_off", 503, 503, "ai_unavailable"),
        ("kill_switch", 503, 503, "ai_unavailable"),
    ],
)
async def test_entitlement_matrix(app, client, desktop_http, ctx, owner_engine, state, gen, read, code):
    uid, d, sc = await synced_indexed(client, desktop_http, ctx, story())
    u = await get_user(ctx, uid)
    async with ctx.sessionmaker() as s:
        if state in ("pause", "freeze", "lockout"):
            await admin.change_status(ctx, s, STAFF, user_id=u.id, action=state, reason=REASON,
                                      expected_version=u.version, meta=RequestMeta())
        elif state == "canceled":
            await admin.update_entitlements(ctx, s, STAFF, user_id=u.id, changes={"subscription_status": "canceled"},
                                            reason=REASON, expected_version=u.version, meta=RequestMeta())
    if state == "revoke":
        async with make_client(app, ADMIN, ADMIN) as a:
            await staff_login(a, ctx, await make_staff(ctx, "support"))
            detail = (await a.get(f"/admin/v1/users/{uid}")).json()
            r = await a.post(f"/admin/v1/users/{uid}/devices/{detail['devices'][0]['id']}/revoke",
                             json={"reason": REASON, "expected_version": detail["version"]}, headers=csrf(a))
            assert r.status_code == 200
    elif state in ("app_disabled", "app_ai_off"):
        col = "status = 'disabled'" if state == "app_disabled" else "ai_enabled = false"
        async with owner_engine.begin() as c:
            await c.execute(text(f"UPDATE app_registry SET {col} WHERE app_id = 'branch'"))
    elif state == "kill_switch":
        ctx.settings.cbg_ai_enabled = False
    try:
        got = await _hit(sc, sc.project_id)
    finally:
        ctx.settings.cbg_ai_enabled = True
    for name, r in got.items():
        want = read if name in ("status", "models") else gen
        assert r.status_code == want, (state, name, r.text)
        if code and want >= 400:
            assert r.json()["code"] == code, (state, name)


async def test_no_auth_and_staff_cookie_rejected(app, client, ctx):
    async with make_client(app, API, None) as anon:
        for method, path in (("POST", "/assist"), ("GET", "/openai/v1/models"), ("GET", "/index-status?project_id=x")):
            assert (await anon.request(method, f"/api/v1/ai{path}", json={})).status_code == 401
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        async with make_client(app, API, ADMIN) as api_with_staff:
            for c in a.cookies.jar:
                api_with_staff.cookies.set(c.name, c.value or "")
            r = await api_with_staff.get("/api/v1/ai/openai/v1/models")
            assert r.status_code == 401
        # And /api/* is never served on the admin host.
        assert (await a.get("/api/v1/ai/openai/v1/models")).status_code == 404


async def test_web_cookie_session_with_csrf(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    r = await client.post("/api/v1/ai/retrieve", json={"project_id": sc.project_id, "query": "bridge"})
    assert r.status_code == 403  # cookie session without CSRF
    r = await client.post("/api/v1/ai/retrieve", json={"project_id": sc.project_id, "query": "bridge"},
                          headers=csrf(client))
    assert r.status_code == 200, r.text


# --------------------------------------------------------------------- guard ---


def guard_memory() -> dict:
    return {
        "rejected": [
            branch_core.idea_fingerprint("What if Mara had a twin sister?"),
            branch_core.create_fingerprint("character", "Ghost Rider"),
        ],
        "dismissed_findings": [{
            "fingerprint": f"model:model|gap|character:{TOBIN}|manuscript_scene:{S2}",
            "evidence": "whatever",
        }],
        "intentional": [{
            "fingerprint": f"model:model|gap|world:{WORLD}",
            "evidence": branch_core.branch_hash("[]"),
            "title": "On purpose", "at": "2027-01-01T00:00:00.000Z",
        }],
    }


async def test_guard_on_assist(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(memory=guard_memory()))
    motivation_fp = branch_core.field_fingerprint("character", MARA, "motivation", json.dumps("To forget the river."))
    r = await ai(sc)("POST", "/assist", json=assist_body(
        sc.project_id, feature="field_assist", intent="fill", writer_input="CASSETTE guard-wire",
        anchor={"entity_type": "character", "entity_id": MARA}, recent_rejections=[motivation_fp]))
    assert r.status_code == 200, r.text
    body = r.json()
    res = body["result"]
    assert set(res) == {"message", "questions", "ideas", "proposals"}
    assert [i["text"] for i in res["ideas"]] == ["What if the bridge remembers every crossing?"]
    kept = [(p["kind"], p["entity_type"], p["entity_id"]) for p in res["proposals"]]
    assert kept == [("update", "character", MARA), ("create", "character", None)]
    assert res["proposals"][0]["fields"][0]["field"] == "description"
    assert res["proposals"][1]["records"][0]["fields"][0]["value"] == "Ilse"
    # out of scope: idea cite + update target; prose: scene text; rejected: synced memory ×2 + recent ×1
    assert body["dropped"] == {"quotes": 0, "out_of_scope": 2, "rejected": 3, "prose": 1, "schema": 0}
    assert body["model"] == "cbg-standard" and body["revision"] == 1 and body["index_lag"] == 0
    assert any(s["kind"] == "record" and s["entity_id"] == MARA for s in body["sources"])  # the anchor


async def test_guard_on_consult_findings(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(memory=guard_memory()))
    r = await ai(sc)("POST", "/consult", json={"project_id": sc.project_id, "lens": "gap",
                                               "writer_input": "CASSETTE findings"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["findings"]) == 1
    f = body["findings"][0]
    assert f["certainty"] == "gap" and f["lens"] == "gap" and f["rule"] == "model"
    assert f["fingerprint"] == f"model:model|gap|character:{MARA}|manuscript_scene:{S1}"
    assert f["evidence"] == branch_core.branch_hash(json.dumps(["The bridge held."]))
    passage = next(s for s in f["sources"] if s["kind"] == "passage")
    assert passage["excerpt"] == "The bridge held."
    assert branch_core.utf16_slice(S1_PROSE, passage["char_start"], passage["char_end"]) == "The bridge held."
    # fabricated quote, out-of-scope subject, contradiction, dismissed + intentional
    assert body["dropped"] == {"quotes": 1, "out_of_scope": 1, "rejected": 2, "prose": 0, "schema": 1}
    assert body["model"] == "cbg-review"


async def test_prose_dump_replaced_and_repair(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    r = await ai(sc)("POST", "/assist", json=assist_body(sc.project_id, writer_input="CASSETTE prose-dump"))
    body = r.json()
    assert body["dropped"]["prose"] == 1 and "prose is yours to write" in body["result"]["message"]
    r = await ai(sc)("POST", "/assist", json=assist_body(sc.project_id, writer_input="CASSETTE repair"))
    assert r.json()["result"]["questions"] == [{"text": "Which crossing matters most?"}]
    assert len([c for c in ctx.llm.calls if c["meta"].get("repair")]) == 1
    r = await ai(sc)("POST", "/assist", json=assist_body(sc.project_id, writer_input="CASSETTE malformed"))
    # Phase 13 Stage 3 (intended change): an Ask answers with the command wire, so its empty result also carries
    # empty "commands" and "prose_edits"
    assert r.json()["result"] == {"message": None, "questions": [], "ideas": [], "proposals": [], "commands": [],
                                  "prose_edits": []}
    assert r.json()["dropped"]["schema"] == 1


async def test_architect_summary_with_full_anchor_scenes(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    r = await ai(sc)("POST", "/assist", json=assist_body(
        sc.project_id, feature="manuscript_sync", intent="summary", anchor={"plot_node_id": NODE_CROSSING}))
    body = r.json()
    p = body["result"]["proposals"][0]
    assert (p["entity_type"], p["entity_id"], p["fields"][0]["field"]) == ("plot_node", NODE_CROSSING, "actual_summary")
    # The plot node's linked scene is in the prompt in full, and returned as a verbatim source.
    assert any(s.get("scene_id") == S1 and s["excerpt"] == S1_PROSE for s in body["sources"])
    assert S1_PROSE in ctx.llm.calls[-1]["messages"][1]["content"]


async def test_unknown_route_and_other_project(client, desktop_http, ctx, app):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    r = await ai(sc)("POST", "/assist", json=assist_body(sc.project_id, feature="image", intent="whatifs"))
    assert r.status_code == 400 and r.json()["code"] == "unsupported_request"
    r = await ai(sc)("POST", "/assist", json=assist_body("00000000-0000-0000-0000-000000000000"))
    assert r.status_code == 404


async def test_one_persona_for_every_specialist(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    for feature, intent in (("ask", "ask"), ("brainstorm", "whatifs"), ("manuscript_sync", "summary")):
        assert (await ai(sc)("POST", "/assist", json=assist_body(sc.project_id, feature=feature, intent=intent))).status_code == 200
    assert (await ai(sc)("POST", "/consult", json={"project_id": sc.project_id, "lens": "logic"})).status_code == 200
    systems = [c["messages"][0]["content"] for c in ctx.llm.calls]
    assert len(systems) == 4 and all(s.startswith(contract.persona()) for s in systems)
    for name in ("developmental_editor", "story_architect", "brainstorm_partner", "continuity_showrunner",
                 "conversation_partner", "Showrunner", "Architect", "Brainstorm Partner"):
        assert all(name not in s for s in systems)  # never another name or voice


# ------------------------------------------------------------ writer profile ---


async def test_writer_profile_adherence(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = ai(sc)

    async def system(**kw) -> str:  # noqa: ANN003
        assert (await call("POST", "/assist", json=assist_body(sc.project_id, **kw))).status_code == 200
        return ctx.llm.calls[-1]["messages"][0]["content"]

    # No client brief → the synced profile (include_in_files && send_brief).
    s = await system()
    assert contract.directness_note("balanced") in s and "Tone: spare" in s and "bridge, ash" in s
    # send_brief=false → nothing about the writer at all.
    s = await system(send_brief=False)
    assert "ABOUT THE WRITER" not in s and contract.directness_note("balanced") not in s and "spare" not in s
    # The client brief beats the vault profile.
    s = await system(writer_brief={"directness": "direct", "avoid": "adverbs and clichés", "signature_words": ["lantern"]})
    assert contract.directness_note("direct") in s and "Avoid: adverbs and clichés" in s and "lantern" in s
    assert "Tone: spare" not in s


async def test_vault_profile_not_sent_when_profile_says_no(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(profile={"send_brief": False}))
    assert (await ai(sc)("POST", "/assist", json=assist_body(sc.project_id))).status_code == 200
    assert "ABOUT THE WRITER" not in ctx.llm.calls[-1]["messages"][0]["content"]


# ------------------------------------------------------------- never mutates ---


async def test_ai_calls_never_mutate_the_vault(client, desktop_http, ctx, owner_engine, tmp_path):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story(memory=guard_memory()))

    async def snapshot() -> tuple:
        rows = []
        for sql in (
            "SELECT id, head_revision, encode(head_root, 'hex'), total_bytes, updated_at FROM projects",
            "SELECT project_id, revision, encode(root_hash, 'hex') FROM project_revisions ORDER BY 1, 2",
            "SELECT project_id, path, encode(blob_hash, 'hex') FROM project_entries ORDER BY 1, 2",
            "SELECT project_id, source_path, table_name, record_key, encode(fingerprint, 'hex') FROM project_records "
            "ORDER BY 1, 2, 3, 4",
            "SELECT user_id, encode(content_hash, 'hex'), object_key FROM blobs ORDER BY 1, 2",
        ):
            rows.append(tuple(map(tuple, await owner_rows(owner_engine, sql))))
        files = tuple(sorted((str(p), p.read_bytes()) for p in Path(tmp_path / "blobs").rglob("*") if p.is_file()))
        return (*rows, files)

    before = await snapshot()
    call = ai(sc)
    for wi in ("CASSETTE guard-wire", "CASSETTE prose-dump", None):
        await call("POST", "/assist", json=assist_body(sc.project_id, writer_input=wi))
    await call("POST", "/assist", json=assist_body(sc.project_id, feature="manuscript_sync", intent="summary",
                                                   anchor={"plot_node_id": NODE_CROSSING}))
    await call("POST", "/consult", json={"project_id": sc.project_id, "lens": "all", "writer_input": "CASSETTE findings"})
    await call("POST", "/retrieve", json={"project_id": sc.project_id, "query": "bridge"})
    await call("POST", "/openai/v1/chat/completions", json={"model": "cbg-standard", "messages": [
        {"role": "user", "content": "hi"}], "response_format": wire_rf()})
    assert await snapshot() == before


# --------------------------------------------------------------- OpenAI tier ---


async def test_openai_tier_contract_bound(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = ai(sc)
    models = (await call("GET", "/openai/v1/models")).json()
    assert models == {"object": "list", "data": [{"id": a, "object": "model", "owned_by": "cbg"}
                                                 for a in ("cbg-fast", "cbg-review", "cbg-standard")]}
    msgs = [{"role": "system", "content": "client system"}, {"role": "user", "content": "Review this."}]
    for bad in (
        {"model": "cbg-standard", "messages": msgs},
        {"model": "cbg-standard", "messages": msgs, "response_format": {"type": "json_object"}},
        {"model": "cbg-standard", "messages": msgs, "response_format": {"type": "json_schema", "json_schema": {
            "name": "essay", "schema": {"type": "object", "properties": {"essay": {"type": "string"}}}}}},
        {"model": "gpt-4o", "messages": msgs, "response_format": wire_rf()},
        {"model": "cbg-standard", "messages": [{"role": "tool", "content": "x"}], "response_format": wire_rf()},
    ):
        r = await call("POST", "/openai/v1/chat/completions", json=bad)
        assert r.status_code == 400 and r.json()["code"] == "unsupported_request", bad
    r = await call("POST", "/openai/v1/chat/completions", json={"model": "cbg-standard", "messages": msgs,
                                                                 "response_format": wire_rf(), "max_tokens": 99999})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion" and body["model"] == "cbg-standard"
    content = json.loads(body["choices"][0]["message"]["content"])
    assert content["proposals"] == [] and content["questions"] == [{"text": "What is Mara waiting for?"}]
    assert r.headers["x-cbg-dropped"] == "quotes=0,out_of_scope=0,rejected=0,prose=1,schema=0"
    assert "Qwen" not in r.text and "usage" not in body  # no upstream names, no token meters
    sent = ctx.llm.calls[-1]
    assert sent["messages"][0]["role"] == "system" and "CBG GATEWAY RULES" in sent["messages"][0]["content"]
    assert sent["messages"][0]["content"].startswith(contract.persona())
    assert sent["messages"][1:] == msgs and sent["max_tokens"] == ctx.settings.cbg_ai_max_output_tokens


async def test_openai_tier_streaming_and_findings(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    rf = {"type": "json_schema", "json_schema": {"name": "f", "schema": contract.findings_schema()}}
    r = await ai(sc)("POST", "/openai/v1/chat/completions", json={
        "model": "cbg-review", "stream": True, "response_format": rf,
        "messages": [{"role": "user", "content": "Review."}]})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = [e for e in r.text.split("\n\n") if e]
    assert all(e.startswith("data: ") for e in events) and events[-1] == "data: [DONE]"
    chunks = [json.loads(e[6:]) for e in events[:-1]]
    assert all(c["object"] == "chat.completion.chunk" and c["model"] == "cbg-review" for c in chunks)
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    findings = json.loads(content)["findings"]
    assert [f["certainty"] for f in findings] == ["gap"]  # the contradiction was dropped
    assert r.headers["x-cbg-dropped"].endswith("schema=1")


# ------------------------------------------------------------------ fair use ---


async def test_fair_use_burst_and_usage(client, desktop_http, ctx, clock, owner_engine):
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    ctx.settings.cbg_ai_burst = 3
    call = ai(sc)
    for _ in range(3):
        assert (await call("POST", "/retrieve", json={"project_id": sc.project_id, "query": "bridge"})).status_code == 200
    r = await call("POST", "/retrieve", json={"project_id": sc.project_id, "query": "bridge"})
    assert r.status_code == 429
    assert r.json() == {"code": "fair_use_limited", "message": fairuse.MESSAGE, "retry_after": 3}
    assert r.headers["Retry-After"] == "3"
    clock.advance(timedelta(seconds=3))
    assert (await call("POST", "/assist", json=assist_body(sc.project_id))).status_code == 200
    usage = {r[0]: r[1:] for r in await owner_rows(owner_engine, "SELECT feature, requests, input_tokens > 0 FROM"
                                                                 " ai_usage WHERE user_id = CAST(:u AS uuid)", u=uid)}
    # Phase 13 Stage 1b (intended change): Ask has its own conversation specialist
    assert usage == {"retrieve": (3, False), "assist:conversation_partner": (1, True)}


async def test_fair_use_concurrency_soft_ceiling_and_consult_cap(client, desktop_http, ctx, clock, owner_engine):
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    import uuid as _uuid

    u = _uuid.UUID(uid)
    assert await fairuse.admit(ctx, u, generation=True) is True
    assert await fairuse.admit(ctx, u, generation=True) is True
    with pytest.raises(ApiError) as e:
        await fairuse.admit(ctx, u, generation=True)
    assert e.value.status == 429 and e.value.extra["retry_after"] == 120
    await fairuse.release(ctx, u)
    assert await fairuse.admit(ctx, u, generation=True) is True
    clock.advance(timedelta(seconds=121))  # a crashed request's lease expires on its own
    assert await fairuse.admit(ctx, u, generation=True) is True

    # Daily soft ceiling: the bucket refills 4× slower, never a hard wall.
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE ai_buckets SET tokens = 0, inflight = 0 WHERE user_id = :u"), {"u": u})
    with pytest.raises(ApiError) as e:
        await fairuse.admit(ctx, u, generation=False)
    assert e.value.extra["retry_after"] == 3
    async with owner_engine.begin() as c:
        await c.execute(text("INSERT INTO ai_usage (user_id, day, feature, requests) VALUES (:u, :d, 'assist:x', 600)"),
                        {"u": u, "d": clock.now().date()})
    with pytest.raises(ApiError) as e:
        await fairuse.admit(ctx, u, generation=False)
    assert e.value.extra["retry_after"] == 12

    # Consult runs per day.
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE ai_buckets SET tokens = 20 WHERE user_id = :u"), {"u": u})
        await c.execute(text("INSERT INTO ai_usage (user_id, day, feature, requests) VALUES (:u, :d, "
                             "'consult:continuity_showrunner', 30)"), {"u": u, "d": clock.now().date()})
    r = await ai(sc)("POST", "/consult", json={"project_id": sc.project_id, "lens": "gap"})
    assert r.status_code == 429 and set(r.json()) == {"code", "message", "retry_after"}


# ------------------------------------------------------------------ upstream ---


def _completion(content: dict) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": json.dumps(content)}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


async def test_upstream_swap_is_config_only(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        who = "fireworks" if req.url.host == "api.fireworks.example" else "vllm"
        return httpx.Response(200, json=_completion({"message": f"from {who}", "questions": [], "ideas": [],
                                                     "proposals": []}))

    transport = httpx.MockTransport(handler)
    for provider, base, expect in (
        ("fireworks", "https://api.fireworks.example/inference/v1", "from fireworks"),
        ("vllm", "http://vllm.internal:8000/v1", "from vllm"),
        ("openrouter", "https://openrouter.example/api/v1", "from vllm"),
    ):
        s = make_settings(cbg_llm_provider=provider, cbg_llm_base_url=base, cbg_llm_api_key="sk-upstream-secret",
                          cbg_llm_models="cbg-standard=acme/m1|32768|4096|1,cbg-fast=acme/m2|32768|2048|0,"
                                         "cbg-review=acme/m3|32768|4096|1")
        ctx.llm = LlmUpstream(s, transport=transport)
        r = await ai(sc)("POST", "/assist", json=assist_body(sc.project_id))
        assert r.status_code == 200 and r.json()["result"]["message"] == expect
        sent = json.loads(seen[-1].content)
        assert str(seen[-1].url) == base + "/chat/completions"
        assert seen[-1].headers["authorization"] == "Bearer sk-upstream-secret"
        assert sent["model"] == "acme/m1" and sent["response_format"]["type"] == "json_schema"
        assert sent["max_tokens"] <= 4096
        if provider == "openrouter":
            assert sent["provider"] == {"data_collection": "deny", "zdr": True}  # ZDR-only routing (D3-1)
        else:
            assert "provider" not in sent
        assert "sk-upstream-secret" not in r.text and "acme/m1" not in r.text


async def test_upstream_failures_and_breaker(client, desktop_http, ctx, caplog):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    calls = {"n": 0}

    def flaky(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": "upstream detail acme/m1 sk-upstream-secret"})

    def slow(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    s = make_settings(cbg_llm_provider="vllm", cbg_llm_base_url="http://vllm.internal/v1",
                      cbg_llm_api_key="sk-upstream-secret", cbg_llm_breaker_failures=2)
    for handler in (flaky, slow):
        up = LlmUpstream(s, transport=httpx.MockTransport(handler))
        up.backoff_base = 0
        ctx.llm = up
        r = await ai(sc)("POST", "/assist", json=assist_body(sc.project_id))
        assert r.status_code == 503 and r.json()["code"] == "ai_unavailable"
        assert "sk-upstream-secret" not in r.text and "acme" not in r.text and "vllm" not in r.text
    assert calls["n"] == 1 + s.cbg_llm_retries  # retried with backoff on 5xx
    # Breaker: after N failed requests the circuit opens and the upstream is not called.
    up = LlmUpstream(s, transport=httpx.MockTransport(flaky))
    up.backoff_base = 0
    ctx.llm = up
    for _ in range(2):
        await ai(sc)("POST", "/assist", json=assist_body(sc.project_id))
    before = calls["n"]
    r = await ai(sc)("POST", "/assist", json=assist_body(sc.project_id))
    assert r.status_code == 503 and calls["n"] == before
    # Cassette-level outage too (same path, no network).
    from app.ai.upstream import CassetteUpstream
    from tests.conftest import CASSETTES

    ctx.llm = CassetteUpstream.from_dir(CASSETTES, ctx.settings)
    r = await ai(sc)("POST", "/assist", json=assist_body(sc.project_id, writer_input="CASSETTE upstream-down"))
    assert r.status_code == 503
    assert "sk-upstream-secret" not in caplog.text


# ------------------------------------------------------------------- privacy ---


async def test_prose_sentinel_never_leaks(app, client, desktop_http, ctx, owner_engine, caplog):
    caplog.set_level(logging.DEBUG)
    prose = {S1: f"{S1_PROSE}\n\n{SENTINEL} waited by the lighthouse stairs with the silver key."}
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, story(prose))
    call = ai(sc)
    r = await call("POST", "/retrieve", json={"project_id": sc.project_id, "query": f"{SENTINEL} silver key"})
    assert SENTINEL in r.text  # the owner gets their own verbatim excerpt…
    await call("POST", "/assist", json=assist_body(sc.project_id, writer_input=f"Where is {SENTINEL}?"))
    await call("POST", "/consult", json={"project_id": sc.project_id, "lens": "gap", "writer_input": SENTINEL})
    await call("POST", "/assist", json=assist_body(sc.project_id, writer_input=f"CASSETTE upstream-down {SENTINEL}"))
    bad = await call("POST", "/assist", json=assist_body(sc.project_id, feature="nope", writer_input=SENTINEL))
    assert SENTINEL not in bad.text
    # …but never logs, the DB (index, usage, jobs, audit) or the staff view.
    assert SENTINEL not in caplog.text
    for rec in caplog.records:
        assert SENTINEL not in json.dumps(rec.__dict__, default=str)
    for table in ("rag_chunks", "rag_sources", "index_jobs", "ai_usage", "ai_buckets", "admin_audit_logs",
                  "embedding_models"):
        dump = await owner_rows(owner_engine, f"SELECT CAST(t AS text) FROM {table} t")
        assert all(SENTINEL not in row[0] and SENTINEL.lower() not in row[0].lower() for row in dump), table
    async with make_client(app, ADMIN, ADMIN) as a:
        await staff_login(a, ctx, await make_staff(ctx, "super_admin"))
        detail = await a.get(f"/admin/v1/users/{uid}")
    assert detail.status_code == 200 and SENTINEL not in detail.text
    ai_view = detail.json()["ai"]
    assert ai_view["index"] == [{"kind": "story", "ai_index": True, "state": "up_to_date",
                                 "sources": ai_view["index"][0]["sources"], "chunks": ai_view["index"][0]["chunks"],
                                 "lag": 0}]
    assert ai_view["usage"][0]["requests"] >= 3 and ai_view["usage"][0]["errors"] == 1
    assert set(ai_view["usage"][0]) == {"day", "requests", "input_tokens", "output_tokens", "dropped", "errors",
                                        "characters", "cache_hits", "images"}  # counts only


# -------------------------------------------------------------------- config ---


def test_contract_pins_match_branch():
    c = contract.contract()
    for part, pin in contract.PINNED.items():
        assert contract.canonical_hash(c[part]) == pin
    # Phase 14 Stage 1A (intended change): regenerated from the Branch commit that added the Writers' Room (persona v3,
    # the Sandbox Lead's persona v1, its rules, the side tools, recall and the caps); chat tools and rules, the canvas
    # tools and rules, wire, findings, command and ripple schemas are unchanged.
    # Phase 14 Stage 1B (intended change): regenerated from the Branch commit that added Notebooks & Writing Clusters
    # and named the Lead Kofi (persona, agent names, the Lead's persona and rules, lead_tools; page_draft_tools and
    # page_caps are new); the persona versions are unchanged
    # Phase 14 Stage 1C (intended change): the contract is regenerated at Branch 6245b56 (stage_tool)
    # Phase 14 Stage 1D (intended change): the contract regenerated at Branch 11610a4
    # Phase 14 Stage 4 (intended change): regenerated at Branch ab12651 (Kanu's wiki tools; chat_tools, chat_system)
    # Phase 16 Stage B (intended change): regenerated at Branch ecd3abe (agent_choices is new; every other part is as it was)
    assert c["branch_commit"] == "ecd3abe" and c["persona_version"] == 3 and c["lead_persona_version"] == 1
    assert contract.canvas_tool() == "write_canvas"
    assert contract.schema_kind(c["ripple_schema"]) == "ripple"
    assert contract.schema_kind(c["command_wire_schema"]) == "command"
    assert contract.schema_kind(c["wire_schema"]) == "wire"
    assert contract.schema_kind(c["findings_schema"]) == "findings"
    assert contract.schema_kind({**c["wire_schema"], "additionalProperties": True}) is None
