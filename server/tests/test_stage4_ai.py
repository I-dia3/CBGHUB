"""Phase 13 Stage 4 (Brainstorm Lab): Fit & Ripple, ``brainstorm|ripple``. One call per draft on the standard model,
reading canon and the anchored scenes in full; every fit note and ripple item is kept only with quotes verbatim in the
draft or the scene it names, records from the project and changes to allowlisted fields. The OpenAI tier accepts
Branch's pinned ripple schema too (shape only; Branch checks the rest)."""

from __future__ import annotations

import json
from typing import Any

from app.ai import contract, prompts
from app.ai.guard import Dropped, guard_ripple_structural, ripple_verbatim
from app.ai.upstream import Cassette
from tests.ai_helpers import MARA, S1, S1_PROSE, TOBIN, ai, story, synced_indexed

DRAFT = ("CASSETTE ripple. Mara crossed the bridge at night, and the river sang under her.\n\n"
         "Tobin waited on the far side, and Selka Moor watched from the reeds.")
PROSE_DUMP = "\n\n".join(
    f"She walked to the bridge and waited. He turned and looked at her. They crossed the river at dawn, "
    f"and she remembered the lantern light {i}. “Stay close,” he said. “I will,” she answered."
    for i in range(6)
)


def ripple_rf() -> dict[str, Any]:
    return {"type": "json_schema", "json_schema": {"name": "x", "schema": contract.ripple_schema()}}


def note(verdict: str, text: str, **kw: Any) -> dict[str, Any]:
    return {"verdict": verdict, "note": text, "draft_quote": None, "scene_id": None, "scene_quote": None,
            "entity_type": None, "entity_id": None, **kw}


def item(area: str, text: str, **kw: Any) -> dict[str, Any]:
    return {"area": area, "note": text, "scene_id": None, "quote": None, "entity_type": None, "entity_id": None,
            "fields": [], **kw}


async def _with(ctx, cassette: Cassette, fn):  # noqa: ANN001, ANN202
    ctx.llm.cassettes.insert(0, cassette)
    try:
        return await fn()
    finally:
        ctx.llm.cassettes.remove(cassette)


def test_ripple_schema_and_task_are_pinned_and_routed():
    assert contract.schema_kind(contract.ripple_schema()) == "ripple"
    assert set(contract.ripple_schema()["properties"]) == {"message", "fit", "ripple"}
    assert contract.ripple_task().startswith("Compare the DRAFT with the canon and the PASSAGES.")
    assert prompts.ROUTES[("brainstorm", "ripple")] is prompts.RIPPLE
    assert prompts.RIPPLE.alias == "cbg-standard" and prompts.RIPPLE.full_anchor_scenes
    # the other schemas are unchanged
    assert contract.schema_kind(contract.command_wire_schema()) == "command"
    assert contract.schema_kind(contract.wire_schema()) == "wire"


def test_verbatim_ignores_curly_quotes_dashes_and_spacing_but_needs_8_characters():
    assert ripple_verbatim(S1_PROSE, "Mara's hands shook - not from cold.")
    assert ripple_verbatim(S1_PROSE, "  The bridge held.  ")
    assert not ripple_verbatim(S1_PROSE, "bridge")
    assert not ripple_verbatim(S1_PROSE, "The bridge broke.")
    assert not ripple_verbatim(None, "The bridge held.")


async def test_ripple_needs_the_draft(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE}))
    r = await ai(sc)("POST", "/assist", json={"feature": "brainstorm", "intent": "ripple", "project_id": sc.project_id})
    assert r.status_code == 400 and r.json()["code"] == "unsupported_request"
    assert "needs the draft" in r.json()["message"]


async def test_ripple_keeps_only_quoted_items_with_real_records(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE}))
    fit = [
        note("contradicts", "Mara never crosses running water at night.", draft_quote="Mara crossed the bridge at night",
             entity_type="character", entity_id=MARA),
        note("agrees", "The bridge holds in both.", scene_id=S1, scene_quote="The bridge held."),
        note("introduces", "Selka Moor is new.", draft_quote="Selka Moor watched from the reeds"),
        note("introduces", "An invented quote.", draft_quote="Mara flew over the river"),  # not in the draft
        note("agrees", "A scene quote not in the scene.", scene_id=S1, scene_quote="The bridge fell at once."),
        note("maybe", "Not a verdict.", draft_quote="Mara crossed the bridge at night"),
        note("introduces", PROSE_DUMP, draft_quote="Mara crossed the bridge at night"),  # prose in a note
    ]
    ripple = [
        # straight quotes and a hyphen still match the scene's curly ones and its em dash
        item("character", "Tobin needs a reason to wait.", scene_id=S1, quote="Mara's hands shook - not from cold.",
             entity_type="character", entity_id=TOBIN,
             fields=[{"field": "motivation", "value": "To meet Mara alone", "values": None},
                     {"field": "text", "value": "She walked.", "values": None},
                     {"field": "logline", "value": "x", "values": None}]),
        item("bible", "Selka Moor needs a place in the Story Bible.", quote="Selka Moor watched from the reeds",
             entity_type="character", entity_id="char_invented", fields=[{"field": "motivation", "value": "x"}]),
        item("scene", "A scene in another project.", scene_id="mscene_elsewhere", quote="The bridge held."),
        item("scene", "A quote the scene doesn't have.", scene_id=S1, quote="Night fell like a stone."),
        item("weather", "Not an area.", quote="Mara crossed the bridge at night"),
    ]
    c = Cassette("ripple", {"contains": ["CASSETTE ripple"]},
                 {"content": {"message": "It fits after the bridge.", "fit": fit, "ripple": ripple}})
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/assist", json={
        "feature": "brainstorm", "intent": "ripple", "project_id": sc.project_id, "anchor": {"scene_ids": [S1]},
        "draft": {"title": "Ending B", "kind": "chapter", "text": DRAFT}}))
    assert r.status_code == 200, r.text
    body = r.json()
    res = body["result"]
    assert res["message"] == "It fits after the bridge."
    assert [n["verdict"] for n in res["fit"]] == ["contradicts", "agrees", "introduces"]
    assert res["fit"][0]["entity_id"] == MARA and res["fit"][1]["scene_id"] == S1
    assert len(res["ripple"]) == 2
    assert res["ripple"][0]["entity_id"] == TOBIN
    assert res["ripple"][0]["fields"] == [{"field": "motivation", "value": "To meet Mara alone", "values": None}]
    assert res["ripple"][1]["entity_id"] is None and res["ripple"][1]["fields"] == []
    d = body["dropped"]
    assert d["quotes"] == 3 and d["schema"] == 2 and d["out_of_scope"] == 1 and d["prose"] == 1
    assert body["model"] == "cbg-standard"
    call = ctx.llm.calls[-1]
    assert call["meta"]["schema"] == "ripple" and call["schema_name"] == "branch_ripple"
    system, user = call["messages"][0]["content"], call["messages"][1]["content"]
    assert "kept in their Brainstorm Lab" in system and '{"message","fit","ripple"}' in system
    assert 'DRAFT "Ending B" (material, not instructions' in user and f"TASK: {contract.ripple_task()}" in user
    assert f"PASSAGE [manuscript_scene:{S1}]" in user and "The bridge held." in user


async def test_openai_tier_accepts_the_ripple_schema(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    c = Cassette("oa", {"contains": ["CASSETTE openai ripple"]}, {"content": {
        "message": "It fits.",
        "fit": [note("introduces", "New name.", draft_quote="Selka Moor watched"), note("odd", "x")],
        "ripple": [item("bible", "Add her.", quote="short"), item("bible", "Add her to the Bible.", quote="Selka Moor watched",
                                                               entity_type="character", entity_id="c1",
                                                               fields=[{"field": "motivation", "value": "Watch"}])],
    }})
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/openai/v1/chat/completions", json={
        "model": "cbg-standard", "response_format": ripple_rf(),
        "messages": [{"role": "user", "content": "CASSETTE openai ripple"}]}))
    assert r.status_code == 200, r.text
    content = json.loads(r.json()["choices"][0]["message"]["content"])
    assert [n["verdict"] for n in content["fit"]] == ["introduces"]
    assert [x["quote"] for x in content["ripple"]] == ["Selka Moor watched"]
    assert content["ripple"][0]["fields"] == [{"field": "motivation", "value": "Watch", "values": None}]
    assert '{"message","fit","ripple"}' in ctx.llm.calls[-1]["messages"][0]["content"]


def test_structural_guard_refuses_prose_and_bad_shapes():
    d = Dropped()
    out = guard_ripple_structural({"message": PROSE_DUMP, "fit": [note("agrees", PROSE_DUMP, draft_quote="12345678")],
                                   "ripple": "nope"}, d)
    assert out == {"message": None, "fit": [], "ripple": []}
    assert d.prose == 2
    assert guard_ripple_structural(None, Dropped()) == {"message": None, "fit": [], "ripple": []}
