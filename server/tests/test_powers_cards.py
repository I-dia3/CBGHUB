"""Phase 14 Stage 2 (Branch schema 18): power systems and progression stages as read-only canon cards.

Powers data is read only while the module is on (a universe's switch governs its books); off, nothing of it is
a record, a card or in scope, and it stays in the vault untouched. character_powers is never a card.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.ai import indexer
from app.ai.canon import APPEARANCE, CARD_TABLES, Canon, Rec, load_canon, render_card
from app.services import sync
from tests.ai_helpers import MARA, S2, STORY, STORY_ID, patch, synced_indexed
from tests.helpers import fixture_bytes

STAMP = {"created_at": "2026-12-22T10:00:00.000Z", "created_by": "creator",
         "last_updated_at": "2026-12-22T10:00:00.000Z", "last_updated_by": "creator"}
SYS = "psys_tide"
POW = "cpow_mara"


def _powers(t: dict[str, Any]) -> None:
    t["power_systems"] = {SYS: {
        **STAMP, "id": SYS, "story_id": STORY_ID, "name": "Tidebinding", "kind": "magic",
        "source": "The moon's pull on salt water", "costs": "Blood for every tide turned",
        "tiers": [{"id": "tier_b", "name": "Adept", "order": 2}, {"id": "tier_a", "name": "Initiate", "order": 1}],
        "abilities": [{"id": "abl_call", "name": "Call the tide", "tier_id": "tier_b"}],
        "stat_names": ["Range"],
    }}
    t["character_powers"] = {POW: {**STAMP, "id": POW, "story_id": STORY_ID, "character_id": MARA, "system_id": SYS}}
    t["progression_stages"] = {
        "stg_2": {**STAMP, "id": "stg_2", "story_id": STORY_ID, "character_power_id": POW, "order": 2, "name": "Adept",
                  "tier_id": "tier_b", "ability_ids": ["abl_call"], "power_level": 3, "stats": {"Range": 40},
                  "anchor": {"scene_id": S2}, "image_asset_key": "img_adept"},
        "stg_1": {**STAMP, "id": "stg_1", "story_id": STORY_ID, "character_power_id": POW, "order": 1,
                  "name": "Initiate", "tier_id": "tier_a"},
    }
    t["image_assets"] = {"img_adept": {"asset_key": "img_adept", "story_id": STORY_ID, "file_name": "adept.webp",
                                       "mime_type": "image/webp", "width": 10, "height": 10, "byte_size": 10,
                                       "usage": "story", "visual_description": "Mara, eyes silver, sleeves wet."}}


def _project(on: bool) -> bytes:
    def edit(doc: dict[str, Any]) -> None:
        t = doc["tables"]
        _powers(t)
        if on:
            t["stories"][STORY_ID]["modules"] = {"powers": True}

    return patch(fixture_bytes(STORY), json_edits={"data/story.json": edit})


async def _canon(client, desktop_http, ctx, data: bytes) -> tuple[Canon, str, str]:  # noqa: ANN001
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    async with ctx.sessionmaker() as session:
        p = await sync.get_project(session, uuid.UUID(uid), uuid.UUID(sc.project_id))
        return await load_canon(ctx, session, p), uid, sc.project_id


def test_power_tables_are_cards_and_character_powers_is_not():
    assert {"power_systems", "shared_power_systems", "progression_stages"} <= set(CARD_TABLES)
    assert "character_powers" not in CARD_TABLES


async def test_powers_on_cards_scope_and_progression(client, desktop_http, ctx):
    canon, _, _ = await _canon(client, desktop_http, ctx, _project(True))
    assert canon.in_scope("power_system", SYS) and canon.in_scope("progression_stage", "stg_2")
    assert not canon.in_scope("character_power", POW)

    system = render_card(canon, canon.record("power_system", SYS)).splitlines()
    assert system[0] == "Power system: Tidebinding"
    assert "Tiers: Initiate → Adept" in system  # in ladder order, not stored order
    assert "Abilities: Call the tide (Adept)" in system
    assert "Costs: Blood for every tide turned" in system and "Stats: Range" in system

    stage = render_card(canon, canon.record("progression_stage", "stg_2")).splitlines()
    assert stage[0] == "Stage: Mara · Adept"
    assert "System: Tidebinding" in stage and "Tier: Adept" in stage
    assert any(x.startswith("From: Chapter 1") and "Scene 2" in x for x in stage)
    assert "Unlocks: Call the tide" in stage and "Power level: 3" in stage and "Stats: Range 40" in stage
    assert stage[-1] == f"{APPEARANCE}: Mara, eyes silver, sleeves wet."

    mara = render_card(canon, canon.record("character", MARA))
    assert "Progression (Tidebinding): Initiate → Adept" in mara.splitlines()


async def test_powers_off_reads_nothing(client, desktop_http, ctx):
    canon, _, _ = await _canon(client, desktop_http, ctx, _project(False))
    assert not any(t in ("power_system", "progression_stage") for t, _ in canon.records)
    assert canon.character_powers == {}
    assert "Progression" not in render_card(canon, canon.record("character", MARA))
    assert all(r.table not in ("power_systems", "progression_stages") for r in canon.records.values())


async def test_indexer_cards_follow_the_switch(client, desktop_http, ctx):
    canon, _, _ = await _canon(client, desktop_http, ctx, _project(True))
    desired = indexer._desired(canon)
    tables = {meta["table_name"] for kind, _, meta in desired.values() if kind == "record"}
    assert {"power_systems", "progression_stages"} <= tables and "character_powers" not in tables
    off, _, _ = await _canon(client, desktop_http, ctx, _project(False))
    tables = {meta["table_name"] for kind, _, meta in indexer._desired(off).values() if kind == "record"}
    assert not tables & {"power_systems", "progression_stages", "character_powers"}


def test_universe_switch_governs_its_books():
    canon = Canon(project_id=uuid.uuid4(), user_id=uuid.uuid4(), kind="universe", revision=1)
    canon.records[("universe", "u1")] = Rec("universe", "universes", "universe.json", "u1", None, {"name": "U"})
    # A book's own switch does not count inside a universe
    canon.records[("story", "s1")] = Rec("story", "stories", "stories/s1.json", "s1", "s1",
                                         {"title": "B1", "modules": {"powers": True}})
    from app.ai.canon import _powers_on

    assert not _powers_on(canon)
    canon.records[("universe", "u1")].data["modules"] = {"powers": True}
    assert _powers_on(canon)


def test_stage_card_without_a_character_or_system_still_renders():
    canon = Canon(project_id=uuid.uuid4(), user_id=uuid.uuid4(), kind="story", revision=1)
    rec = Rec("progression_stage", "progression_stages", "data/story.json", "stg", "s1",
              {"name": "Lost", "order": 1, "anchor": {"event_id": "missing"}, "power_level": True})
    assert render_card(canon, rec).splitlines() == ["Stage: Lost", "Order: 1"]
