"""Phase 14 Stage 3 (Branch schema 18): a book's own factions and items as read-only canon cards, and the expanded
item card (category, drawbacks, item rules, holder, chain of custody) for Kanu, Kofi and the Consultant.

story_factions and story_artifacts are read as faction and artifact records, as the universe's are. A forging
system (the story's item rules) is read whether or not Powers is on. Nothing here changes the contract.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.ai import contract, indexer
from app.ai.canon import CARD_TABLES, ITEM_TABLES, Canon, Rec, card_entity_type, load_canon, render_card
from app.ai.retriever import retrieve
from app.services import sync
from tests.ai_helpers import MARA, S2, S3, STORY, STORY_ID, TOBIN, patch, synced_indexed
from tests.helpers import fixture_bytes

STAMP = {"created_at": "2026-12-22T10:00:00.000Z", "created_by": "creator",
         "last_updated_at": "2026-12-22T10:00:00.000Z", "last_updated_by": "creator"}
FORGE = "psys_forge"
MAGIC = "psys_tide"
CROWN = "art_crown"
CHOIR = "fac_choir"


def _items(t: dict[str, Any]) -> None:
    t["power_systems"] = {
        FORGE: {**STAMP, "id": FORGE, "story_id": STORY_ID, "name": "The Old Forging", "kind": "forging",
                "rules": "Salt and a true name", "tiers": [{"id": "tier_m", "name": "Masterwork", "order": 1}],
                "abilities": [{"id": "abl_still", "name": "Still the sea"}]},
        MAGIC: {**STAMP, "id": MAGIC, "story_id": STORY_ID, "name": "Tidebinding", "kind": "magic"},
    }
    t["story_artifacts"] = {CROWN: {
        **STAMP, "id": CROWN, "story_id": STORY_ID, "name": "Salt Crown", "category": "relic",
        "description": "A circlet of grey salt", "properties": "Cold to the touch",
        "drawbacks": "It drinks its wearer's memories", "origin": "Forged under The Old Forging",
        "system_id": FORGE, "tier_id": "tier_m", "ability_ids": ["abl_still", "abl_gone"], "stats": {"Weight": 2},
        "world_ids": [], "holder_id": TOBIN,
        "custody": [
            {"id": "c1", "holder_type": "character", "holder_id": MARA, "note": "Forged it"},
            {"id": "c2", "holder_type": "unknown", "note": "Lost", "from_scene_id": S2},
            {"id": "c3", "holder_type": "character", "holder_id": TOBIN, "note": "Found", "from_scene_id": S3},
        ],
    }}
    t["story_factions"] = {CHOIR: {**STAMP, "id": CHOIR, "story_id": STORY_ID, "name": "The Salt Choir",
                                   "goals": "To drown the past", "world_ids": [], "member_ids": [MARA, "char_gone"]}}


def _project(powers: bool = False) -> bytes:
    def edit(doc: dict[str, Any]) -> None:
        _items(doc["tables"])
        if powers:
            doc["tables"]["stories"][STORY_ID]["modules"] = {"powers": True}

    return patch(fixture_bytes(STORY), json_edits={"data/story.json": edit})


async def _canon(client, desktop_http, ctx, data: bytes):  # noqa: ANN001, ANN202
    uid, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    async with ctx.sessionmaker() as session:
        p = await sync.get_project(session, uuid.UUID(uid), uuid.UUID(sc.project_id))
        return await load_canon(ctx, session, p), uid, sc.project_id


def test_story_item_tables_are_cards_and_not_contract_tables():
    assert {"story_factions", "story_artifacts"} <= set(CARD_TABLES)
    assert card_entity_type("story_artifacts") == "artifact" and card_entity_type("story_factions") == "faction"
    assert card_entity_type("artifacts") == "artifact" and card_entity_type("power_systems") == "power_system"
    assert card_entity_type("characters") == "character" and card_entity_type("character_powers") is None
    # No contract change: Stage 3 reads these tables itself
    assert not set(ITEM_TABLES) & set(contract.table_entity_types())


async def test_item_and_faction_cards_with_powers_off(client, desktop_http, ctx):
    canon, _, _ = await _canon(client, desktop_http, ctx, _project())
    assert canon.in_scope("artifact", CROWN) and canon.in_scope("faction", CHOIR)
    # The item rules count with Powers off; another system does not
    assert canon.in_scope("power_system", FORGE) and not canon.in_scope("power_system", MAGIC)

    card = render_card(canon, canon.record("artifact", CROWN)).splitlines()
    assert card[0] == "Artifact: Salt Crown"
    assert "Description: A circlet of grey salt" in card
    for line in ("Category: Relic", "Properties: Cold to the touch", "Drawbacks: It drinks its wearer's memories",
                 "Origin: Forged under The Old Forging", "Item rules: The Old Forging · Masterwork",
                 "Grants: Still the sea", "Stats: Weight 2", "Held by: Tobin"):
        assert line in card, line
    custody = next(x for x in card if x.startswith("Custody: "))
    assert custody.startswith("Custody: Mara → Lost (from Chapter 1") and "Scene 2" in custody
    assert custody.split(" → ")[2].startswith("Tobin (from Chapter 2")

    faction = render_card(canon, canon.record("faction", CHOIR)).splitlines()
    assert faction[0] == "Faction: The Salt Choir"
    assert "Goals: To drown the past" in faction and "Members: Mara" in faction  # a removed member is left out

    forge = render_card(canon, canon.record("power_system", FORGE)).splitlines()
    assert forge[0] == "Power system: The Old Forging" and "Kind: forging" in forge


async def test_powers_on_reads_every_system(client, desktop_http, ctx):
    canon, _, _ = await _canon(client, desktop_http, ctx, _project(powers=True))
    assert canon.in_scope("power_system", FORGE) and canon.in_scope("power_system", MAGIC)


async def test_indexed_and_retrieved(client, desktop_http, ctx):
    canon, _, _ = await _canon(client, desktop_http, ctx, _project())
    tables = {meta["table_name"] for kind, _, meta in indexer._desired(canon).values() if kind == "record"}
    assert {"story_artifacts", "story_factions", "power_systems"} <= tables
    async with ctx.sessionmaker() as s:
        got = await retrieve(ctx, s, canon, ctx.embedder, "Salt Crown relic drowned memories", k=40, kinds=("record",))
    served = {(x["kind"], x.get("entity_id")) for x in got.sources()}
    assert ("record", CROWN) in served and ("record", CHOIR) in served and ("record", FORGE) in served
    crown = next(r for r in got.records if r.rec.key == CROWN)
    assert "Custody: " in crown.card and "Drawbacks: " in crown.card


def test_phase09_artifact_card_is_unchanged_but_for_its_holder():
    canon = Canon(project_id=uuid.uuid4(), user_id=uuid.uuid4(), kind="universe", revision=1)
    canon.records[("character", "hero")] = Rec("character", "shared_characters", "universe.json", "hero", None,
                                               {"name": "Mara"})
    rec = Rec("artifact", "artifacts", "universe.json", "key", None,
              {"name": "Brass Key", "description": "Opens the drowned door", "world_ids": ["w1"], "holder_id": "hero"})
    assert render_card(canon, rec).splitlines() == ["Artifact: Brass Key", "Description: Opens the drowned door",
                                                    "Held by: Mara"]
    rec.data.pop("holder_id")
    assert render_card(canon, rec).splitlines() == ["Artifact: Brass Key", "Description: Opens the drowned door"]


def test_custody_edge_cases_render():
    canon = Canon(project_id=uuid.uuid4(), user_id=uuid.uuid4(), kind="story", revision=1)
    rec = Rec("artifact", "story_artifacts", "data/story.json", "a", "s1", {
        "name": "Ember Key", "category": "unknown-kind", "system_id": "gone", "location_id": "gone",
        "custody": [{"id": "c1", "holder_type": "character", "holder_id": "removed", "until_event_id": "e1"}],
    })
    assert render_card(canon, rec).splitlines() == ["Artifact: Ember Key", "Held by: no one", "Custody: Removed"]
