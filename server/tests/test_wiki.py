"""Phase 14 Stage 4 (Branch schema 18): the Living Wiki on cbg-platform.

- Kanu's wiki tools (update_wiki_article, add_canon_note, add_progression_stage, record_custody) come pinned in
  Branch's chat tools: Kanu's, in Ask only. Kofi (the Lead) has none of them, in the Desk or a canvas, and a canvas
  never has them. Branch runs every call (Lane 1, with Undo; a shared record becomes a Proposal); the platform only
  forwards the call.
- Approved lore sections (lore_sections, shared_lore_sections) are indexed as read-only canon cards, like Stage 3's
  tables (card_entity_type). A [[link]] reads as the words it shows.
- Story Sync's wiki area: a lore section's body is lore, not manuscript prose, so the guard keeps it.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.ai import contract, indexer
from app.ai.canon import CARD_TABLES, LORE_TABLES, Canon, Rec, card_entity_type, load_canon, render_card
from app.ai.guard import Dropped, _targets_prose, guard_wire
from app.ai.retriever import retrieve
from app.ai.upstream import Cassette
from app.api.ai_schemas import ChatIn
from app.services import sync
from tests.ai_helpers import MARA, STORY, STORY_ID, TOBIN, ai, patch, story, synced_indexed
from tests.helpers import fixture_bytes
from tests.test_stage3_ai import _with
from tests.test_writers_room import desk_body, tc, tools

WIKI = ("update_wiki_article", "add_canon_note", "add_progression_stage", "record_custody")
STAMP = {"created_at": "2026-12-22T10:00:00.000Z", "created_by": "creator",
         "last_updated_at": "2026-12-22T10:00:00.000Z", "last_updated_by": "creator"}
HISTORY = "lore_history"
VOW = "lore_vow"


# --- the tools ---------------------------------------------------------------------------------------------------------

def test_the_contract_pins_the_wiki_tools_for_kanu_in_ask_only():
    chat = contract.chat_tools()
    for name in WIKI:
        assert name in chat, name
        params = chat[name]["function"]["parameters"]
        assert params["additionalProperties"] is False, name
        assert name in contract.offered_tools("kanu", "ask"), name
        for agent, mode in (("kanu", "canvas"), ("lead", "desk"), ("lead", "canvas")):
            assert name not in contract.offered_tools(agent, mode), (name, agent, mode)
    # Nothing deletes: the article tool writes one section; its modes never remove one
    art = chat["update_wiki_article"]["function"]["parameters"]
    assert sorted(art["required"]) == ["body", "entity", "heading", "mode"]
    assert art["properties"]["mode"]["enum"] == ["new", "replace", "append"]
    assert not any("delete" in n or "remove" in n for n in chat)
    # Kofi stays read-only: none of Kanu's canon or wiki tools is the Lead's
    assert not set(WIKI) & set(contract.lead_tools())
    assert not set(WIKI) & set(contract.canvas_tools())


async def test_kanu_is_offered_the_wiki_tools_and_its_call_comes_back(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = tc("update_wiki_article", {"entity": "Mara", "heading": "History", "mode": "new", "body": "Raised by the [[Salt Choir]]."}, "call_w")
    c = Cassette("wk0", {"specialist": "chat", "contains": ["WIKI first"]}, {"message": None, "tool_calls": [call]})
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/chat", json={
        "project_id": sc.project_id, "messages": [{"role": "user", "content": "WIKI first: add Mara's history"}],
        "tools": tools("kanu", "ask", ["read_scene", *WIKI]), "agent": "kanu"}))
    assert r.status_code == 200, r.text
    assert r.json()["tool_calls"] == [call]
    assert [t["function"]["name"] for t in ctx.llm.calls[-1]["tools"]] == ["read_scene", *WIKI]
    assert ctx.llm.calls[-1]["meta"]["agent"] == "kanu"


async def test_kofi_and_a_canvas_are_refused_the_wiki_tools(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = ai(sc)
    chat = contract.chat_tools()
    for name in WIKI:
        wiki = chat[name]
        r = await call("POST", "/chat", json=desk_body(sc.project_id, "Hi", tools=[*tools("lead", "desk"), wiki]))
        assert r.status_code == 400 and r.json()["code"] == "unsupported_request", name
        cv = {"draft_id": "draft_1", "title": "Mill", "text": "The wheel was still.", "brief": ""}
        for agent in ("lead", "kanu"):
            r = await call("POST", "/chat", json={"project_id": sc.project_id, "messages": [{"role": "user", "content": "Hi"}],
                                                  "agent": agent, "mode": "canvas", "canvas": cv, "tools": [*tools(agent, "canvas"), wiki]})
            assert r.status_code == 400 and r.json()["code"] == "unsupported_request", (name, agent)


# --- lore cards --------------------------------------------------------------------------------------------------------

def _lore(t: dict[str, Any]) -> None:
    t["lore_sections"] = {
        HISTORY: {**STAMP, "id": HISTORY, "story_id": STORY_ID, "entity_type": "character", "entity_id": MARA,
                  "heading": "History", "order": 0,
                  "body": "Raised on the salt flats beside [[Character: Tobin #abcd|her brother]]. She never crosses "
                          "running water at night since the [[Drowning]]."},
        VOW: {**STAMP, "id": VOW, "story_id": STORY_ID, "entity_type": "character", "entity_id": "char_gone",
              "heading": "Vow", "order": 0, "body": "A section about a record that is gone."},
    }


def _project() -> bytes:
    return patch(fixture_bytes(STORY), json_edits={"data/story.json": lambda doc: _lore(doc["tables"])})


async def _canon(client, desktop_http, ctx, data: bytes):  # noqa: ANN001, ANN202
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    async with ctx.sessionmaker() as session:
        p = await sync.get_project(session, uuid.UUID(uid), uuid.UUID(sc.project_id))
        return await load_canon(ctx, session, p), uid, sc.project_id


def test_lore_tables_are_cards():
    assert set(LORE_TABLES) <= set(CARD_TABLES)
    assert card_entity_type("lore_sections") == "lore_section"
    assert card_entity_type("shared_lore_sections") == "lore_section"
    # The contract names the same tables (Branch's story_table_of / shared_table_of)
    assert contract.table_entity_types().get("lore_sections") == "lore_section"
    assert contract.table_entity_types().get("shared_lore_sections") == "lore_section"


async def test_lore_section_cards(client, desktop_http, ctx):
    canon, _, _ = await _canon(client, desktop_http, ctx, _project())
    assert canon.in_scope("lore_section", HISTORY)
    card = render_card(canon, canon.record("lore_section", HISTORY)).splitlines()
    assert card[0] == "Lore section: Mara · History"
    assert "About: Character Mara" in card
    body = next(x for x in card if x.startswith("Section: "))
    # A link reads as the words it shows; the kind and the #id never show
    assert "beside her brother." in body and "since the Drowning." in body
    assert "[[" not in body and "#abcd" not in body and TOBIN not in body
    gone = render_card(canon, canon.record("lore_section", VOW)).splitlines()
    assert gone[0] == "Lore section: Vow" and not any(x.startswith("About: ") for x in gone)


async def test_lore_sections_are_indexed_and_retrieved(client, desktop_http, ctx):
    canon, _, _ = await _canon(client, desktop_http, ctx, _project())
    tables = {meta["table_name"] for kind, _, meta in indexer._desired(canon).values() if kind == "record"}
    assert "lore_sections" in tables
    async with ctx.sessionmaker() as s:
        got = await retrieve(ctx, s, canon, ctx.embedder, "Mara salt flats running water at night history", k=40, kinds=("record",))
    served = {(x["kind"], x.get("entity_id")) for x in got.sources()}
    assert ("record", HISTORY) in served


def test_a_long_section_is_clipped_on_its_card():
    canon = Canon(project_id=uuid.uuid4(), user_id=uuid.uuid4(), kind="universe", revision=1)
    canon.records[("faction", "f1")] = Rec("faction", "factions", "universe.json", "f1", None, {"name": "The Salt Choir"})
    rec = Rec("lore_section", "shared_lore_sections", "universe.json", "s1", None,
              {"entity_type": "faction", "entity_id": "f1", "heading": "Hymns", "body": "La " * 5000})
    card = render_card(canon, rec).splitlines()
    assert card[:2] == ["Lore section: The Salt Choir · Hymns", "About: Faction The Salt Choir"]
    assert len(card[2]) <= len("Section: ") + 4000


# --- Story Sync's wiki area ------------------------------------------------------------------------------------------------

def test_the_guard_keeps_a_lore_body_and_still_drops_prose():
    assert not _targets_prose("lore_section", "body")
    assert _targets_prose("manuscript_scene", "body") and _targets_prose("character", "body")
    assert "lore_section" in contract.contract()["creatable"]
    wire = {"proposals": [
        {"kind": "create", "entity_type": "lore_section", "records": [{"ref": "r1", "entity_type": "lore_section", "fields": [
            {"field": "entity_type", "value": "character"}, {"field": "entity_id", "value": MARA},
            {"field": "heading", "value": "Fears"}, {"field": "body", "value": "She will not cross running water at night."}]}],
         "evidence": [{"scene_id": "mscene_1", "quote": "running water"}]},
        {"kind": "update", "entity_type": "manuscript_scene", "entity_id": "mscene_1", "fields": [{"field": "body", "value": "New prose"}]},
    ]}
    dropped = Dropped()
    out = guard_wire(wire, None, set(), dropped)
    kept = out["proposals"]
    assert len(kept) == 1 and kept[0]["entity_type"] == "lore_section"
    assert {f["field"] for f in kept[0]["records"][0]["fields"]} == {"entity_type", "entity_id", "heading", "body"}
    assert dropped.prose == 1


def test_the_sync_task_asks_for_wiki_additions_never_rewrites():
    from app.ai.prompts import task_of

    t = task_of("sync")
    assert "lore_section create" in t and "never a rewrite" in t


def test_kanus_whole_ask_set_fits_a_request():
    # Phase 14 Stage 4: the request cap holds every tool Kanu may be offered in Ask, with the wiki tools, and more
    offered = list(contract.offered_tools("kanu", "ask").values())
    assert len(offered) == 21
    body = ChatIn.model_validate({"project_id": str(uuid.uuid4()), "messages": [{"role": "user", "content": "Hi"}], "tools": offered})
    assert len(body.tools) == 21
