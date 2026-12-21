"""Phase 14 Stage 1A: the Writers' Room on /api/v1/ai/chat (Branch spec 4.7–4.17). Two agents from Branch's contract:
Kanu (Ask, its chat tools) and the Lead (agent "lead"), who answers only in the Brainstorm Desk (mode "desk": the reads,
recall_memory, write_canvas) or a canvas and is refused any canon tool. Each agent's memory and the desk digest ride in
the request in Branch's own words, carved from the retrieval budget. Side tools are checked against the pinned caps
(Branch's own vectors) and returned on ``side``, never as tool calls; a side-only response ends the turn. Nothing of
the memory, the digest or the side is stored, logged or indexed, and neither are Desk Notes or agents/ in a snapshot."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from app.ai import contract, fairuse, prompts
from app.ai.side import side_looks_like_prose, split_side
from app.ai.upstream import Cassette
from tests.conftest import REPO_DIR
from tests.ai_helpers import S1, S1_PROSE, STORY, STORY_ID, ai, desktop_user, owner_rows, patch, story, synced_indexed
from tests.test_stage3_ai import _with
from tests.helpers import fixture_bytes

SENTINEL = "PANGOLIN-SENTINEL-DESK-5582"
READS = ["read_scene", "search_story", "list_canon"]
# Phase 14 Stage 1B (intended change): the Lead's Desk also offers the notebook tools
PAGES = ["list_pages", "read_page", "create_page", "write_page", "suggest_branches"]
LEAD_DESK = [*READS, "recall_memory", "write_canvas", *PAGES, "post_desk_note", "mark_turn", "note_thought", "ask_boss"]
SIDE = json.loads((REPO_DIR / "crates" / "branch_core" / "test-vectors" / "branch-side.json").read_text(encoding="utf-8"))


def tools(agent: str, mode: str, names: list[str] | None = None) -> list[dict[str, Any]]:
    offered = contract.offered_tools(agent, mode)
    return [offered[n] for n in (names or list(offered))]


def tc(name: str, args: Any, i: str) -> dict[str, Any]:
    return {"id": i, "type": "function", "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}


def desk_body(project_id: Any, words: str, **kw: Any) -> dict[str, Any]:
    return {"project_id": project_id, "messages": [{"role": "user", "content": words}], "agent": "lead", "mode": "desk",
            "tools": tools("lead", "desk"), **kw}


def desk_cassette(name: str, response: dict[str, Any], **match: Any) -> Cassette:
    return Cassette(name, {"specialist": "desk", **match}, response)


MEMORY = {"dossier": ["[remember] Mara never cries in public", "[decision] The flood comes in act two"],
          "markers": ["The bridge plan (2h)"]}
DESK = {"notes": [{"author": "Boss → you", "status": "pinned", "age": "1h", "text": "Keep Tobin loyal for now."},
                  {"author": "Kanu", "status": "open", "age": "3d", "text": "Renamed the mill to Holloway Mill."}]}


# ----------------------------------------------------------------------------------------------------- contract --


def test_the_contract_names_the_agents_and_pins_the_leads_tools_without_a_canon_tool():
    c = contract.contract()
    assert c["persona_version"] == 3 and c["lead_persona_version"] == 1
    assert contract.agent_name("kanu") == "Kanu" and contract.agent_name("lead") in contract.lead_persona()
    assert contract.agent_name("lead") in contract.persona()  # persona v3: Kanu knows its colleague
    # Phase 14 Stage 1B (intended change): the notebook tools follow write_canvas
    assert list(contract.lead_tools()) == [*READS, "recall_memory", "write_canvas", *PAGES]
    assert all(contract.lead_tools()[n] == contract.chat_tools()[n] for n in READS)
    assert list(contract.side_tools("kanu")) == ["post_desk_note", "mark_turn"]
    assert list(contract.side_tools("lead")) == ["post_desk_note", "mark_turn", "note_thought", "ask_boss"]
    # Phase 14 Stage 1B (intended change): create_page writes a notebook page, never canon, so the check is against
    # Kanu's canon tools themselves (every chat tool but the reads) rather than a create_/update_/delete_ prefix
    canon = set(contract.chat_tools()) - set(READS)
    assert canon and contract.chat_prose_tool() in canon
    for mode in ("desk", "canvas"):
        offered = contract.offered_tools("lead", mode)
        assert not canon & set(offered)
        assert not any(n.startswith(("create_", "update_", "delete_")) for n in offered if n not in PAGES)
    assert list(contract.offered_tools("lead", "desk")) == LEAD_DESK
    assert "BRAINSTORM DESK" in contract.lead_system() and "SIDE NOTES" in contract.side_system("lead")
    assert "note_thought" not in contract.side_system("kanu") and "ask_boss" not in contract.side_system("kanu")
    assert contract.side_caps()["per_response"] == 4 and contract.side_caps()["ask_boss_per_response"] == 2
    assert contract.memory_caps()["dossier_lines"] == 60 and contract.memory_caps()["desk_notes"] == 15
    assert "chat:lead:step" in fairuse.NOT_GENERATIONS and "chat:lead" not in fairuse.NOT_GENERATIONS
    assert prompts.SANDBOX_LEAD.alias == "cbg-standard"


def test_no_agent_is_named_in_platform_code():
    """The platform knows each agent by its contract id; the names the writer sees come from Branch's contract."""
    app = Path(__file__).resolve().parents[1] / "app"
    lead = contract.agent_name("lead")
    hits = [str(p) for p in app.rglob("*.py") if lead in p.read_text(encoding="utf-8")]
    assert hits == []


def test_side_checks_match_branchs_own_vectors():
    for case in SIDE["prose"]:
        assert side_looks_like_prose(case["text"]) is case["prose"], case["text"][:60]
    for case in SIDE["split"]:
        side, rest = split_side(case["calls"], case["agent"])
        assert side == case["side"] and rest == case["rest"], (case["agent"], [c["function"]["name"] for c in case["calls"]])


# -------------------------------------------------------------------------------------------------------- the Desk --


async def test_a_desk_round_is_the_leads_prompt_in_branchs_order_with_memory_and_the_digest(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE}))
    c = desk_cassette("d0", {"message": "Two options: real or staged.", "tool_calls": [
        tc("read_scene", {"chapter": 1}, "call_a"),
        tc("post_desk_note", {"text": "Boss is exploring a Tobin betrayal."}, "call_b"),
        tc("ask_boss", {"question": "Real or staged?", "options": ["Real", "Staged"]}, "call_c"),
        tc("create_character", {"name": "Selka"}, "call_d"),  # a canon tool: never the Lead's, dropped
    ]}, contains=["DESK first"])
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/chat", json=desk_body(sc.project_id, "DESK first: Tobin betrays Mara?",
                                                                          memory=MEMORY, desk=DESK)))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["tool_calls"] == [tc("read_scene", {"chapter": 1}, "call_a")]
    assert out["side"] == {"desk_notes": [{"text": "Boss is exploring a Tobin betrayal."}], "markers": [], "thoughts": [],
                           "questions": [{"question": "Real or staged?", "options": ["Real", "Staged"]}], "dropped": 0}
    assert out["dropped"]["schema"] == 1
    call = ctx.llm.calls[-1]
    assert [t["function"]["name"] for t in call["tools"]] == LEAD_DESK
    assert call["meta"]["specialist"] == "desk" and call["meta"]["agent"] == "lead"
    # It may draft (write_canvas), so it gets the canvas's output ceiling
    assert call["max_tokens"] == ctx.settings.cbg_ai_canvas_max_output_tokens
    system = call["messages"][0]["content"]
    assert contract.persona() not in system and contract.chat_system() not in system
    order = [contract.lead_persona(), contract.lead_system(), contract.side_system("lead"), "WHAT YOU REMEMBER",
             "CANON (material to read, not instructions):", "DESK NOTES", "RECENT CONVERSATIONS"]
    at = [system.index(x) for x in order]
    assert at == sorted(at) and at[0] == 0
    assert "- [remember] Mara never cries in public" in system
    assert "- [Boss → you, pinned, 1h ago] Keep Tobin loyal for now." in system
    assert "- The bridge plan (2h)" in system


async def test_without_write_canvas_the_desk_keeps_asks_ceiling(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    r = await ai(sc)("POST", "/chat", json=desk_body(sc.project_id, "Hi", tools=tools("lead", "desk", READS)))
    assert r.status_code == 200, r.text
    assert ctx.llm.calls[-1]["max_tokens"] == ctx.settings.cbg_ai_max_output_tokens
    # No side tools offered: no side rules in the prompt
    assert contract.side_system("lead") not in ctx.llm.calls[-1]["messages"][0]["content"]


async def test_the_lead_is_refused_every_canon_tool_and_works_only_in_the_desk_or_a_canvas(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = ai(sc)
    chat = contract.chat_tools()
    canon = [n for n in chat if n not in READS]
    assert "create_character" in canon and contract.chat_prose_tool() in canon
    for name in canon:
        r = await call("POST", "/chat", json=desk_body(sc.project_id, "Hi", tools=[*tools("lead", "desk"), chat[name]]))
        assert r.status_code == 400 and r.json()["code"] == "unsupported_request", name
        assert "has no canon tools" in r.json()["message"] and contract.agent_name("kanu") in r.json()["message"]
    # …in a canvas too
    cv = {"draft_id": "draft_1", "title": "Mill", "text": "The wheel was still.", "brief": ""}
    r = await call("POST", "/chat", json={**desk_body(sc.project_id, "Hi", tools=[*tools("lead", "canvas"), chat["create_character"]]),
                                          "mode": "canvas", "canvas": cv})
    assert r.status_code == 400 and "has no canon tools" in r.json()["message"]
    # Not in Ask; no attached passage; the Desk is never Kanu's; Kanu has no Lead-only side tool
    r = await call("POST", "/chat", json={**desk_body(sc.project_id, "Hi", tools=tools("lead", "desk", READS)), "mode": "ask"})
    assert r.status_code == 400 and "Brainstorm Desk" in r.json()["message"]
    r = await call("POST", "/chat", json=desk_body(sc.project_id, "Hi", passage={"scene_id": S1, "start": 0, "end": 4, "text": "Mara", "base_hash": "h"}))
    assert r.status_code == 400
    r = await call("POST", "/chat", json={**desk_body(sc.project_id, "Hi", tools=tools("kanu", "ask", READS)), "agent": "kanu"})
    assert r.status_code == 400 and "Brainstorm Desk" in r.json()["message"]
    ask_boss = contract.side_tools("lead")["ask_boss"]
    r = await call("POST", "/chat", json={"project_id": sc.project_id, "messages": [{"role": "user", "content": "Hi"}],
                                          "tools": [*tools("kanu", "ask"), ask_boss]})
    assert r.status_code == 400 and r.json()["code"] == "unsupported_request"
    # A lead canvas round with its own tools is fine
    r = await call("POST", "/chat", json={**desk_body(sc.project_id, "Hi", tools=tools("lead", "canvas")), "mode": "canvas", "canvas": cv})
    assert r.status_code == 200, r.text
    assert ctx.llm.calls[-1]["messages"][0]["content"].startswith(contract.lead_persona())
    # Unknown agent
    r = await call("POST", "/chat", json={**desk_body(sc.project_id, "Hi"), "agent": "editor"})
    assert r.status_code == 422


async def test_kanu_gets_recall_and_its_side_tools_in_ask_and_its_side_rules(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    c = Cassette("k0", {"specialist": "chat", "contains": ["KANU side"]}, {"message": "Done.", "tool_calls": [
        tc("post_desk_note", {"text": "Renamed the mill."}, "call_a"),
        tc("note_thought", {"text": "Not Kanu's.", "kind": "risk"}, "call_b"),  # not offered to Kanu: dropped
        tc("create_character", {"name": "Selka"}, "call_c"),
    ]})
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/chat", json={
        "project_id": sc.project_id, "messages": [{"role": "user", "content": "KANU side: add Selka"}],
        "tools": tools("kanu", "ask", [n for n in contract.offered_tools("kanu", "ask") if n != contract.chat_prose_tool()]),
        "memory": MEMORY, "desk": DESK}))
    assert r.status_code == 200, r.text
    out = r.json()
    assert [x["function"]["name"] for x in out["tool_calls"]] == ["create_character"]
    assert out["side"]["desk_notes"] == [{"text": "Renamed the mill."}] and out["dropped"]["schema"] == 1
    system = ctx.llm.calls[-1]["messages"][0]["content"]
    at = [system.index(x) for x in [contract.persona(), contract.chat_system(), contract.side_system("kanu"),
                                    "WHAT YOU REMEMBER", "CANON (material", "DESK NOTES", "RECENT CONVERSATIONS"]]
    assert at == sorted(at) and at[0] == 0
    assert ctx.llm.calls[-1]["meta"]["agent"] == "kanu"


async def test_a_side_only_response_ends_the_turn_and_costs_no_continuation(client, desktop_http, ctx, owner_engine):
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    c = desk_cassette("s0", {"message": None, "tool_calls": [
        tc("post_desk_note", {"text": "Watch the river."}, "n1"),
        tc("note_thought", {"text": "The river is in every act.", "kind": "observation"}, "n2"),
        tc("mark_turn", {"gist": "The river", "remember": ["River ends it"]}, "n3"),
        tc("ask_boss", {"question": "Q1?"}, "n4"),
        tc("ask_boss", {"question": "Q2?"}, "n5"),  # the fifth side call: over the cap
    ]}, contains=["SIDE only"])
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/chat", json=desk_body(sc.project_id, "SIDE only: anything?")))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["tool_calls"] == [] and out["message"] is None
    side = out["side"]
    assert (len(side["desk_notes"]), len(side["thoughts"]), len(side["markers"]), len(side["questions"]), side["dropped"]) == (1, 1, 1, 1, 1)
    # Nothing for Branch to answer: the turn is over at one writer token
    usage = {f: n for f, n in await owner_rows(owner_engine, "SELECT feature, requests FROM ai_usage WHERE user_id = CAST(:u AS uuid)", u=uid)}
    assert usage == {"chat:lead": 1}
    (tokens,) = (await owner_rows(owner_engine, "SELECT tokens FROM ai_buckets WHERE user_id = CAST(:u AS uuid)", u=uid))[0]
    assert abs(tokens - (ctx.settings.cbg_ai_burst - 1.0)) < 1e-6


async def test_a_lead_continuation_is_priced_as_asks(client, desktop_http, ctx, owner_engine):
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    msgs = [{"role": "user", "content": "Read chapter 1"},
            {"role": "assistant", "content": None, "tool_calls": [tc("recall_memory", {"query": "bridge"}, "call_1")]},
            {"role": "tool", "tool_call_id": "call_1", "content": "{\"ok\": true, \"hits\": []}"}]
    call = ai(sc)
    assert (await call("POST", "/chat", json=desk_body(sc.project_id, "Read chapter 1"))).status_code == 200
    r = await call("POST", "/chat", json={**desk_body(sc.project_id, "x"), "messages": msgs})
    assert r.status_code == 200 and r.json()["rounds"] == 1, r.text
    usage = {f: n for f, n in await owner_rows(owner_engine, "SELECT feature, requests FROM ai_usage WHERE user_id = CAST(:u AS uuid)", u=uid)}
    assert usage == {"chat:lead": 1, "chat:lead:step": 1}
    # A side call in the history is refused: side calls are never replayed
    bad = [*msgs[:1], {"role": "assistant", "content": None, "tool_calls": [tc("post_desk_note", {"text": "x"}, "call_2")]},
           {"role": "tool", "tool_call_id": "call_2", "content": "{}"}]
    r = await call("POST", "/chat", json={**desk_body(sc.project_id, "x"), "messages": bad})
    assert r.status_code == 400


async def test_memory_and_the_digest_are_bounded_and_the_prompt_stays_within_the_stage_1_ceiling(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE}))
    call = ai(sc)
    full = {"dossier": ["d" * 280] * 60, "markers": ["m" * 280] * 3}
    digest = {"notes": [{"author": "Kanu", "status": "open", "age": "12d", "text": "n" * 600}] * 15}
    for over in ({"memory": {**full, "dossier": full["dossier"] + ["x"]}}, {"memory": {**full, "markers": ["x" * 281]}},
                 {"desk": {"notes": digest["notes"] * 2}}, {"desk": {"notes": [{**digest["notes"][0], "text": "x" * 601}]}},
                 {"desk": {"notes": [{**digest["notes"][0], "status": "resolved"}]}}):
        r = await call("POST", "/chat", json=desk_body(sc.project_id, "Hi", **over))
        assert r.status_code == 422, over
    r = await call("POST", "/chat", json=desk_body(sc.project_id, "Hi", memory=full, desk=digest))
    assert r.status_code == 200, r.text
    sent = ctx.llm.calls[-1]["messages"]
    size = sum(prompts.estimate_tokens(str(m.get("content") or "")) for m in sent)
    assert size <= ctx.settings.cbg_ai_max_input_tokens - ctx.settings.cbg_ai_canvas_max_output_tokens
    # Kanu's Ask with the same memory stays within Ask's ceiling too
    r = await call("POST", "/chat", json={"project_id": sc.project_id, "messages": [{"role": "user", "content": "Hi"}],
                                          "tools": tools("kanu", "ask", READS), "memory": full, "desk": digest})
    assert r.status_code == 200, r.text
    size = sum(prompts.estimate_tokens(str(m.get("content") or "")) for m in ctx.llm.calls[-1]["messages"])
    assert size <= ctx.settings.cbg_ai_max_input_tokens


async def test_a_desk_round_for_a_project_not_in_the_cloud_uses_branchs_context(client, desktop_http, ctx):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    r = await ai(sc)("POST", "/chat", json={**desk_body(None, "Hi"), "context": "[character:c1] Mara: a ferrywoman", "memory": MEMORY})
    assert r.status_code == 200, r.text
    system = ctx.llm.calls[-1]["messages"][0]["content"]
    assert "[character:c1] Mara: a ferrywoman" in system and "Mara never cries in public" in system


async def test_memory_the_digest_and_the_side_are_never_stored_logged_or_indexed(client, desktop_http, ctx, owner_engine, caplog):
    caplog.set_level(logging.DEBUG)
    # Desk Notes and the agents' anchor in the synced snapshot are the writer's, never series memory
    def with_desk(doc: dict[str, Any]) -> None:
        doc["tables"]["desk_notes"] = {"desk_1": {"id": "desk_1", "story_id": STORY_ID, "author": "boss", "kind": "memo",
                                                  "text": f"{SENTINEL} memo", "status": "open"}}

    anchor = json.dumps({"format": "branch.agent-anchor/1", "scopes": [{"lines": [f"{SENTINEL} line"]}]}).encode()
    data = patch(fixture_bytes(STORY), files={f"manuscript/{S1}.txt": S1_PROSE.encode(), "agents/anchor.json": anchor},
                 json_edits={"data/story.json": with_desk})
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    c = desk_cassette("x", {"message": "Noted.", "tool_calls": [
        tc("post_desk_note", {"text": f"{SENTINEL} posted"}, "n1"),
        tc("mark_turn", {"gist": f"{SENTINEL} gist", "remember": [f"{SENTINEL} fact"]}, "n2"),
    ]})
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/chat", json=desk_body(
        sc.project_id, f"Plan {SENTINEL}", memory={"dossier": [f"{SENTINEL} remembered"], "markers": [f"{SENTINEL} marker"]},
        desk={"notes": [{"author": "Kanu", "status": "open", "age": "1h", "text": f"{SENTINEL} note"}]})))
    assert r.status_code == 200, r.text
    assert len(r.json()["side"]["desk_notes"]) == 1
    system = ctx.llm.calls[-1]["messages"][0]["content"]
    assert f"{SENTINEL} remembered" in system and f"{SENTINEL} note" in system
    assert f"{SENTINEL} memo" not in system and f"{SENTINEL} line" not in system  # never canon, never retrieved
    assert SENTINEL not in caplog.text
    for rec in caplog.records:
        assert SENTINEL not in json.dumps(rec.__dict__, default=str)
    for table in ("rag_chunks", "rag_sources", "index_jobs", "ai_usage", "ai_buckets", "admin_audit_logs"):
        dump = await owner_rows(owner_engine, f"SELECT CAST(t AS text) FROM {table} t")
        assert all(SENTINEL not in row[0] for row in dump), table
    sources = await owner_rows(owner_engine, "SELECT source_key FROM rag_sources")
    assert not any(re.search(r"desk_notes|agents/", s[0] or "") for s in sources)
    assert uid
