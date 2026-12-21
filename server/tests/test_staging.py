"""Phase 14 Stage 1C: Send to Kanu on /api/v1/ai/chat (Branch spec, Stage 1C). stage_passage comes pinned from
Branch's contract (``stage_tool``): Kanu's, in Ask, alongside its chat tools; never the Lead's (Desk or canvas) and never
in a canvas. It asks only for placement metadata (scene_id, position, anchor_quote, reason), never the passage, and
its calls come back as ordinary tool calls for Branch to check and stage."""

from __future__ import annotations

from app.ai import contract
from tests.ai_helpers import ai, story, synced_indexed
from tests.test_stage3_ai import _with
from tests.test_writers_room import desk_body, tc, tools
from app.ai.upstream import Cassette

STAGE = "stage_passage"


def test_the_contract_pins_stage_passage_for_kanu_in_ask_only():
    t = contract.stage_tool()
    assert t["function"]["name"] == STAGE
    params = t["function"]["parameters"]
    # placement metadata only: no field carries the passage
    assert sorted(params["properties"]) == ["anchor_quote", "position", "reason", "scene_id"]
    assert params["required"] == ["scene_id", "position", "reason"]
    assert params["additionalProperties"] is False
    assert params["properties"]["position"]["enum"] == ["insert_before", "insert_after", "replace", "append"]
    assert "never" in t["function"]["description"].lower()
    assert STAGE in contract.offered_tools("kanu", "ask")
    assert STAGE not in contract.offered_tools("kanu", "canvas")
    assert STAGE not in contract.offered_tools("lead", "desk")
    assert STAGE not in contract.offered_tools("lead", "canvas")
    assert STAGE not in contract.chat_tools()


async def test_kanu_is_offered_stage_passage_and_its_call_comes_back(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = tc(STAGE, {"scene_id": "mscene_1", "position": "insert_after", "anchor_quote": "The bridge held.", "reason": "It follows the crossing."}, "call_s")
    c = Cassette("st0", {"specialist": "chat", "contains": ["STAGE first"]}, {"message": None, "tool_calls": [call]})
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/chat", json={
        "project_id": sc.project_id, "messages": [{"role": "user", "content": "STAGE first: place this passage"}],
        "tools": tools("kanu", "ask", ["read_scene", STAGE]), "agent": "kanu"}))
    assert r.status_code == 200, r.text
    assert r.json()["tool_calls"] == [call]
    assert [t["function"]["name"] for t in ctx.llm.calls[-1]["tools"]] == ["read_scene", STAGE]
    assert ctx.llm.calls[-1]["meta"]["agent"] == "kanu"


async def test_kofi_and_a_canvas_are_refused_stage_passage(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = ai(sc)
    stage = contract.stage_tool()
    # Kofi in the Desk
    r = await call("POST", "/chat", json=desk_body(sc.project_id, "Hi", tools=[*tools("lead", "desk"), stage]))
    assert r.status_code == 400 and r.json()["code"] == "unsupported_request"
    cv = {"draft_id": "draft_1", "title": "Mill", "text": "The wheel was still.", "brief": ""}
    # Kofi and Kanu in a canvas
    for agent in ("lead", "kanu"):
        r = await call("POST", "/chat", json={"project_id": sc.project_id, "messages": [{"role": "user", "content": "Hi"}],
                                              "agent": agent, "mode": "canvas", "canvas": cv, "tools": [*tools(agent, "canvas"), stage]})
        assert r.status_code == 400 and r.json()["code"] == "unsupported_request", agent
