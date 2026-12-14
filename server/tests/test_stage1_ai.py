"""Phase 13 Stage 1 (Dec 2026 live AI hotfix): reasoning effort and cut-off replies, the Consultant's lenses at
once, Branch's thread turns and Editorial answers in the assist prompt, and background reviews that read
drafting scenes once enough words changed."""

from __future__ import annotations

import json

import httpx


from app.ai.indexer import words_changed
from app.ai.service import SHORTER
from app.ai.upstream import Cassette, LlmUpstream
from tests.ai_helpers import S1, S1_PROSE, S2, ai, story, synced_indexed
from tests.conftest import make_settings
from tests.test_ai_audits import _jobs, push, setup


def _upstream(provider: str, effort: str, seen: list[dict], finish: str = "stop") -> LlmUpstream:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{\"findings\": ["}, "finish_reason": finish}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 4096}})

    s = make_settings(cbg_llm_provider=provider, cbg_llm_base_url="https://api.fireworks.example/inference/v1",
                      cbg_llm_api_key="k", cbg_llm_reasoning_effort=effort,
                      cbg_llm_models="cbg-standard=a/m1|32768|4096|1,cbg-fast=a/m2|32768|2048|1,cbg-review=a/m3|32768|4096|1")
    return LlmUpstream(s, transport=httpx.MockTransport(handler))


async def test_reasoning_effort_and_truncation_flag():
    seen: list[dict] = []
    got = await _upstream("fireworks", "none", seen, finish="length").chat(
        "cbg-review", [{"role": "user", "content": "x"}], schema_name="s", schema={"type": "object"}, max_tokens=4096)
    assert seen[0]["reasoning_effort"] == "none" and got.truncated is True
    # The provider default stays when it is unset, and other providers never get the field
    seen.clear()
    got = await _upstream("fireworks", "", seen).chat(
        "cbg-review", [{"role": "user", "content": "x"}], schema_name="s", schema={"type": "object"}, max_tokens=4096)
    assert "reasoning_effort" not in seen[0] and got.truncated is False
    seen.clear()
    await _upstream("vllm", "none", seen).chat(
        "cbg-review", [{"role": "user", "content": "x"}], schema_name="s", schema={"type": "object"}, max_tokens=4096)
    assert "reasoning_effort" not in seen[0]


async def test_cut_off_reply_is_asked_again_shorter(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    shorter = Cassette("shorter", {"contains": ["CASSETTE cutoff", "was cut off before it ended"]},
                       {"content": {"message": "Short answer.", "questions": [], "ideas": [], "proposals": []}})
    cut = Cassette("cut", {"contains": ["CASSETTE cutoff"]}, {"content": "{\"message\": \"A long ans", "truncated": True})
    ctx.llm.cassettes[:0] = [shorter, cut]
    try:
        r = await ai(sc)("POST", "/assist", json={"feature": "ask", "intent": "ask", "project_id": sc.project_id,
                                                  "writer_input": "CASSETTE cutoff"})
    finally:
        del ctx.llm.cassettes[:2]
    assert r.status_code == 200 and r.json()["result"]["message"] == "Short answer."
    retry = ctx.llm.calls[-1]
    assert retry["meta"]["shorter"] is True and retry["messages"][-1]["content"] == SHORTER
    # The cut-off text is not sent back
    assert all(m["role"] != "assistant" for m in retry["messages"])


async def test_consult_runs_every_lens(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    before = len(ctx.llm.calls)
    r = await ai(sc)("POST", "/consult", json={"project_id": sc.project_id, "lens": "all"})
    assert r.status_code == 200
    lenses = sorted(c["meta"]["lens"] for c in ctx.llm.calls[before:] if not c["meta"].get("repair"))
    assert lenses == ["contradiction", "gap", "logic", "relationship", "world"]
    assert "Report at most 8 findings" in ctx.llm.calls[-1]["messages"][0]["content"]


async def test_thread_turns_and_editorial_answer_reach_the_prompt(client, desktop_http, ctx):
    """The contract Branch relies on: thread_turns (oldest first) and writer_input on an Editorial question."""
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    turns = [{"role": "assistant", "text": "Whose story is this?"}, {"role": "writer", "text": "Mara's, told by Tobin."}]
    r = await ai(sc)("POST", "/assist", json={
        "feature": "editorial_companion", "intent": "questions", "project_id": sc.project_id,
        "anchor": {"stage": "pov"}, "writer_input": "Mara's, told by Tobin.", "thread_turns": turns})
    assert r.status_code == 200
    user = ctx.llm.calls[-1]["messages"][1]["content"]
    assert "CONVERSATION SO FAR" in user
    # Phase 13: the assistant is named Kanu in the conversation it reads (intended change)
    assert user.index("Kanu: Whose story is this?") < user.index("Writer: Mara's, told by Tobin.")
    assert "The writer says: \"Mara's, told by Tobin.\"" in user
    # At most 12 turns, each a writer or assistant turn of at most 2,000 characters
    bad = await ai(sc)("POST", "/assist", json={"feature": "ask", "intent": "ask", "project_id": sc.project_id,
                                                "thread_turns": [{"role": "system", "text": "x"}]})
    assert bad.status_code == 422
    bad = await ai(sc)("POST", "/assist", json={"feature": "ask", "intent": "ask", "project_id": sc.project_id,
                                                "thread_turns": [{"role": "writer", "text": "x"}] * 13})
    assert bad.status_code == 422


def test_words_changed():
    assert words_changed(None, "one two three") == 3
    assert words_changed("The bridge held.", "The bridge held!") == 0
    assert words_changed("The bridge held.", "The bridge fell.") == 1
    assert words_changed("a " * 150, "") == 150


async def test_drafting_scene_reviewed_once_enough_words_changed(client, desktop_http, ctx, owner_engine):
    _, _, sc = await setup(client, desktop_http, ctx)
    # A drafting scene with a few new words: nothing (a typo never spends tokens)
    await push(ctx, sc, story({S1: S1_PROSE, S2: "Rain on the stones."}, save="a",
                              statuses={S1: "completed", S2: "drafting"}))
    assert await _jobs(owner_engine, sc.project_id) == []
    # The same drafting scene grows by 120 words: one auto review of that scene
    grown = "Rain on the stones. " + " ".join(f"word{i}" for i in range(120))
    await push(ctx, sc, story({S1: S1_PROSE, S2: grown}, save="b", statuses={S1: "completed", S2: "drafting"}))
    jobs = await _jobs(owner_engine, sc.project_id)
    assert [(t, s, json.loads(sc_)) for t, s, sc_, *_ in jobs] == [("auto", "queued", {"scene_ids": [S2]})]


async def test_planned_scene_never_qualifies(client, desktop_http, ctx, owner_engine):
    _, _, sc = await setup(client, desktop_http, ctx)
    grown = " ".join(f"word{i}" for i in range(150))
    await push(ctx, sc, story({S1: S1_PROSE, S2: grown}, save="a", statuses={S1: "completed", S2: "planned"}))
    assert await _jobs(owner_engine, sc.project_id) == []

async def test_ask_is_a_conversation(client, desktop_http, ctx, monkeypatch):
    """Phase 13 Stage 1b: Ask answers first (its own conversation role, same model and budget), and a follow-up is
    searched with the writer's earlier words, not the task's."""
    from app.ai import prompts, service

    queries: list[str] = []
    real = service.retrieve

    async def spy(*args, **kwargs):
        queries.append(args[4])
        return await real(*args, **kwargs)

    monkeypatch.setattr(service, "retrieve", spy)
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    turns = [{"role": "writer", "text": "Where does Mara cross the river?"},
             {"role": "assistant", "text": "At the bridge."},
             {"role": "writer", "text": "And her brother?"}]
    r = await ai(sc)("POST", "/assist", json={"feature": "ask", "intent": "ask", "project_id": sc.project_id,
                                              "writer_input": "And her brother?", "thread_turns": turns})
    assert r.status_code == 200
    system, user = (m["content"] for m in ctx.llm.calls[-1]["messages"])
    assert prompts.ROUTES[("ask", "ask")] is prompts.CONVERSATION
    assert prompts.CONVERSATION.alias == prompts.EDITOR.alias and prompts.CONVERSATION.k == prompts.EDITOR.k
    assert prompts.CONVERSATION.budget_tokens == prompts.EDITOR.budget_tokens
    assert "answer what they asked first" in system and prompts.EDITOR.role not in system
    assert "lead with the answer" in user and "Craft advice" in user
    assert queries[-1] == "Where does Mara cross the river? And her brother?"
    # Other requests still search with their task's words
    r = await ai(sc)("POST", "/assist", json={"feature": "brainstorm", "intent": "whatifs", "project_id": sc.project_id})
    assert r.status_code == 200 and queries[-1].startswith(prompts.TASKS["whatifs"])
