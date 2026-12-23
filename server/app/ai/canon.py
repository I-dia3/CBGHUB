"""A project's head revision, read from the encrypted vault into memory only.

Used by the indexer (scene prose, record cards), the retriever (scope, book
and chapter order, verified excerpts) and the guard (scope, quotes, memory).
Nothing read here is ever stored or logged.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

import branch_core
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import contract
from app.context import AppContext
from app.db.models import Project, ProjectEntry, ProjectRecord
from app.services import vault

SCENE_PREFIX = "manuscript/"

# Tables indexed as record cards (spec §3.1) and the fields each card shows, in order.
CARD_TABLES = (
    "characters", "worlds", "locations", "events", "plot_nodes", "canon_notes", "relationships",
    "manuscript_scenes", "universes", "shared_characters", "shared_worlds", "shared_locations",
    "shared_relationships", "factions", "artifacts",
    # Phase 14 Stage 2 (Branch schema 18): only while the Powers module is on (see load_canon); forging systems
    # (a story's item rules) count either way
    "power_systems", "shared_power_systems", "progression_stages",
    # Phase 14 Stage 3 (Branch schema 18): a book's own factions and items
    "story_factions", "story_artifacts",
    # Phase 14 Stage 4 (Branch schema 18): wiki lore sections, a book's and a universe's
    "lore_sections", "shared_lore_sections",
)
# Phase 14 Stage 2: the Powers tables are read here, not through the contract (their tools come in Stage 4).
# character_powers is read only to join a stage to its character and system; it is never a card.
POWER_TABLES = {"power_systems": "power_system", "shared_power_systems": "power_system",
                "progression_stages": "progression_stage"}
_POWER_NOUNS = {"power_system": "Power system", "progression_stage": "Stage"}
# Phase 14 Stage 3: a book's own factions and items are faction and artifact records, as the universe's are; read
# here, not through the contract (their tools come in Stage 4). Branch moves a record between the two tables when
# it is shared, so a key is never in both.
ITEM_TABLES = {"story_factions": "faction", "story_artifacts": "artifact"}
# Phase 14 Stage 4: wiki lore sections (the writer's own text, or Kanu's on the writer's command; a book's edit of a
# universe section is a Proposal until accepted, so only approved text is here). Read here, like the Stage 3 tables.
LORE_TABLES = {"lore_sections": "lore_section", "shared_lore_sections": "lore_section"}
LORE_CARD_MAX = 4000
_ITEM_CATEGORIES = {"relic": "Relic", "weapon": "Weapon", "trinket": "Trinket", "tech": "Tech", "artifact": "Artifact"}
_EXTRA_FIELDS: dict[str, list[tuple[str, str]]] = {
    "character": [("role", "Role")],
    "event": [("time_label", "When")],
    "plot_node": [("node_type", "Kind")],
    "canon_note": [("text", "Note")],
    "manuscript_scene": [("summary", "Summary"), ("actual_summary", "Summary")],
}
_NOT_ON_CARDS = {"id", "story_id", "universe_id", "origin_story_id", "created_at", "created_by", "last_updated_at",
                 "last_updated_by", "sequence_order", "location_id", "pov_character_id", "character_ids",
                 "event_ids", "pays_off", "effects", "time_shift", "status"}


@dataclass(frozen=True, slots=True)
class Rec:
    entity_type: str
    table: str
    source_path: str
    key: str
    story_id: str | None
    data: dict[str, Any]

    @property
    def ref(self) -> str:
        return f"{self.source_path}#{self.table}/{self.key}"

    @property
    def name(self) -> str:
        for k in ("name", "title"):
            v = self.data.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return contract.entity_noun(self.entity_type)


@dataclass(frozen=True, slots=True)
class Scene:
    id: str
    chapter_id: str | None
    story_id: str | None
    title: str
    blob_hash: bytes
    order: tuple[int, int, int]


@dataclass
class Canon:
    project_id: uuid.UUID
    user_id: uuid.UUID
    kind: str
    revision: int
    records: dict[tuple[str, str], Rec] = field(default_factory=dict)
    scenes: dict[str, Scene] = field(default_factory=dict)
    stories: list[str] = field(default_factory=list)
    story_titles: dict[str, str] = field(default_factory=dict)
    chapters: dict[str, dict[str, Any]] = field(default_factory=dict)
    rejected: set[str] = field(default_factory=set)
    intentional: list[dict[str, Any]] = field(default_factory=list)
    dismissed: list[dict[str, Any]] = field(default_factory=list)
    profile: dict[str, Any] | None = None
    # Phase 04: Branch voice casts (table `voice_casts`, keyed by story id)
    voice_casts: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Branch Gallery (schema 13): approved image descriptions, by asset key (image_assets, shared_image_assets)
    image_descriptions: dict[str, str] = field(default_factory=dict)
    # Phase 14 Stage 2: character powers by id (Powers on only), joining stages to characters and systems
    character_powers: dict[str, dict[str, Any]] = field(default_factory=dict)
    fingerprints: dict[str, bytes] = field(default_factory=dict)  # record ref → Phase 02 fingerprint
    _prose: dict[str, str] = field(default_factory=dict)
    _ctx: AppContext | None = None

    # --- scope -----------------------------------------------------------------
    def in_scope(self, entity_type: str, entity_id: str) -> bool:
        if entity_type == "manuscript_scene":
            return entity_id in self.scenes or (entity_type, entity_id) in self.records
        return (entity_type, entity_id) in self.records

    def any_scope(self, entity_id: str) -> bool:
        return entity_id in self.scenes or any(k[1] == entity_id for k in self.records)

    def record(self, entity_type: str, entity_id: str) -> Rec | None:
        return self.records.get((entity_type, entity_id))

    def book_number(self, story_id: str | None) -> int:
        return self.stories.index(story_id) + 1 if story_id in self.stories else 0

    def scene_label(self, scene_id: str) -> str | None:
        """Phase 13 Stage 3b (Branch ``sceneLabel``): where a scene sits, by position as the writer counts it,
        "Chapter 1: “Arrival” · Scene 2: “The mop”" (a first chapter titled "Chapter 3" is still Chapter 1)."""
        rec = self.records.get(("manuscript_scene", scene_id))
        if rec is None:
            return None
        row = rec.data

        def quoted(t: Any) -> str:
            return f": “{t.strip()}”" if isinstance(t, str) and t.strip() else ""

        def order(r: dict[str, Any], key: str) -> tuple[int, str]:
            return (_int(r.get("sequence_order")), key)

        chapter_id = row.get("chapter_id")
        chapters = sorted((k for k, c in self.chapters.items() if c.get("story_id") == row.get("story_id")),
                          key=lambda k: order(self.chapters[k], k))
        siblings = sorted((k for (t, k), r in self.records.items()
                           if t == "manuscript_scene" and r.data.get("chapter_id") == chapter_id),
                          key=lambda k: order(self.records[("manuscript_scene", k)].data, k))
        chapter = (f"Chapter {chapters.index(chapter_id) + 1}{quoted(self.chapters[chapter_id].get('title'))} · "
                   if chapter_id in chapters else "")
        return f"{chapter}Scene {siblings.index(scene_id) + 1}{quoted(row.get('title'))}"

    # --- prose (decrypted on demand, kept in memory for this request only) -----
    async def prose(self, session: AsyncSession, scene_id: str) -> str | None:
        if scene_id in self._prose:
            return self._prose[scene_id]
        scene = self.scenes.get(scene_id)
        if scene is None or self._ctx is None:
            return None
        data = await vault.get_blob(self._ctx, session, self.user_id, scene.blob_hash)
        text = data.decode("utf-8", errors="replace")
        self._prose[scene_id] = text
        return text


def card_entity_type(table: str) -> str | None:
    """The entity type of a card's table: the contract's tables, and those read here (Powers, Stage 3 items)."""
    return ITEM_TABLES.get(table) or LORE_TABLES.get(table) or POWER_TABLES.get(table) or contract.table_entity_types().get(table)


def _tables(doc: Any) -> dict[str, dict[str, Any]]:
    t = doc.get("tables") if isinstance(doc, dict) else None
    return {k: v for k, v in (t or {}).items() if isinstance(v, dict)}


def _int(v: Any, default: int = 1_000_000) -> int:
    return v if isinstance(v, int) else default


async def load_canon(ctx: AppContext, session: AsyncSession, p: Project) -> Canon:
    canon = Canon(project_id=p.id, user_id=p.user_id, kind=p.kind, revision=p.head_revision, _ctx=ctx)
    entries = {e.path: e for e in (await session.scalars(select(ProjectEntry).where(ProjectEntry.project_id == p.id))).all()}
    canon.fingerprints = {
        f"{r.source_path}#{r.table_name}/{r.record_key}": r.fingerprint
        for r in (await session.scalars(select(ProjectRecord).where(ProjectRecord.project_id == p.id))).all()
    }

    async def read_json(path: str) -> Any:
        e = entries.get(path)
        if e is None:
            return None
        try:
            return json.loads(await vault.get_blob(ctx, session, p.user_id, e.blob_hash))
        except ValueError:
            return None

    manifest = await read_json("manifest.json") or {}
    summary = manifest.get("summary") if isinstance(manifest, dict) else None
    listed = [s.get("id") for s in (summary or {}).get("stories", []) if isinstance(s, dict)]

    etypes = contract.table_entity_types()
    scene_rows: dict[str, dict[str, Any]] = {}
    powers: list[Rec] = []
    for path in sorted(x for x in entries if branch_core.is_table_file(x)):
        doc = await read_json(path)
        path_story = path[len("stories/"):-len(".json")] if path.startswith("stories/") else None
        for table, rows in _tables(doc).items():
            if table == "assistant_memory":
                for m in rows.values():
                    if isinstance(m, dict):
                        canon.rejected.update(x for x in m.get("rejected", []) if isinstance(x, str))
                        canon.intentional.extend(x for x in m.get("intentional") or [] if isinstance(x, dict))
                        canon.dismissed.extend(x for x in m.get("dismissed_findings") or [] if isinstance(x, dict))
                continue
            if table == "universe_memory":
                for m in rows.values():
                    if isinstance(m, dict):
                        canon.intentional.extend(x for x in m.get("intentional") or [] if isinstance(x, dict))
                        canon.dismissed.extend(x for x in m.get("dismissed_findings") or [] if isinstance(x, dict))
                continue
            if table == "voice_casts":
                canon.voice_casts.update({k: v for k, v in rows.items() if isinstance(v, dict)})
                continue
            if table in ("image_assets", "shared_image_assets"):
                for k, v in rows.items():
                    d = v.get("visual_description") if isinstance(v, dict) else None
                    if isinstance(d, str) and d.strip():
                        canon.image_descriptions[k] = d.strip()
                continue
            if table == "manuscript_chapters":
                canon.chapters.update({k: v for k, v in rows.items() if isinstance(v, dict)})
            if table == "character_powers":
                canon.character_powers.update({k: v for k, v in rows.items() if isinstance(v, dict)})
                continue
            if table in POWER_TABLES:
                for key, row in rows.items():
                    if isinstance(row, dict):
                        sid = row.get("story_id") or row.get("origin_story_id") or path_story
                        powers.append(Rec(POWER_TABLES[table], table, path, key, sid if isinstance(sid, str) else None, row))
                continue
            etype = ITEM_TABLES.get(table) or LORE_TABLES.get(table) or etypes.get(table)
            if etype is None:
                continue
            for key, row in rows.items():
                if not isinstance(row, dict):
                    continue
                story_id = row.get("story_id") or row.get("origin_story_id") or path_story
                rec = Rec(etype, table, path, key, story_id if isinstance(story_id, str) else None, row)
                canon.records[(etype, key)] = rec
                if table == "manuscript_scenes":
                    scene_rows[key] = row
                if table == "stories":
                    canon.story_titles[key] = rec.name

    stories = [s for s in listed if isinstance(s, str)]
    for sid in sorted(canon.story_titles, key=lambda s: str(canon.records[("story", s)].data.get("created_at", ""))):
        if sid not in stories:
            stories.append(sid)
    canon.stories = stories

    # Phase 14 Stage 2: Powers data counts only while the module is on. A universe's switch governs its books;
    # a standalone story has its own. Off, the data stays in the vault, unread (it is never deleted).
    # Phase 14 Stage 3: a forging system is the story's item rules, always listed in Branch, so it counts either way.
    on = _powers_on(canon)
    for rec in powers:
        if on or (rec.entity_type == "power_system" and rec.data.get("kind") == "forging"):
            canon.records[(rec.entity_type, rec.key)] = rec
    if not on:
        canon.character_powers.clear()

    for path, e in entries.items():
        if not (path.startswith(SCENE_PREFIX) and path.endswith(".txt")):
            continue
        sid = path[len(SCENE_PREFIX):-len(".txt")]
        row = scene_rows.get(sid, {})
        chapter_id = row.get("chapter_id") if isinstance(row.get("chapter_id"), str) else None
        story_id = row.get("story_id") if isinstance(row.get("story_id"), str) else None
        chapter = canon.chapters.get(chapter_id or "", {})
        order = (
            canon.book_number(story_id) or 1_000_000,
            _int(chapter.get("sequence_order")),
            _int(row.get("sequence_order")),
        )
        title = row.get("title") if isinstance(row.get("title"), str) else ""
        canon.scenes[sid] = Scene(sid, chapter_id, story_id, title or "Untitled scene", e.blob_hash, order)

    profile = await read_json("data/writer-profile.json")
    canon.profile = profile if isinstance(profile, dict) else None
    return canon


def _powers_on(canon: Canon) -> bool:
    def on(r: Rec) -> bool:
        m = r.data.get("modules")
        return isinstance(m, dict) and m.get("powers") is True

    universes = [r for (t, _), r in canon.records.items() if t == "universe"]
    if universes:
        return any(on(r) for r in universes)
    return any(on(r) for (t, _), r in canon.records.items() if t == "story")


APPEARANCE = "Appearance (from image)"


def _clip(text: str, limit: int) -> str:
    t = " ".join(text.split())
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"


def _value(v: Any) -> str:
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return ", ".join(x.strip() for x in v if x.strip())
    if isinstance(v, dict) and isinstance(v.get("text"), str):
        return v["text"].strip()
    return ""


def _named(items: Any) -> dict[str, str]:
    """id → name of a system's abilities"""
    return {str(x.get("id")): x["name"].strip() for x in items or []
            if isinstance(x, dict) and isinstance(x.get("name"), str) and x["name"].strip()}


def _tiers(system: Rec | None) -> list[dict[str, Any]]:
    tiers = [t for t in (system.data.get("tiers") if system else None) or [] if isinstance(t, dict)]
    return sorted(tiers, key=lambda t: _int(t.get("order")))


def _anchor_label(canon: Canon, anchor: Any) -> str | None:
    if not isinstance(anchor, dict):
        return None
    if isinstance(anchor.get("scene_id"), str):
        return canon.scene_label(anchor["scene_id"])
    if isinstance(anchor.get("event_id"), str):
        e = canon.record("event", anchor["event_id"])
        return f"Event #{_int(e.data.get('sequence_order'), 0)} “{e.name}”" if e else None
    if isinstance(anchor.get("plot_node_id"), str):
        n = canon.record("plot_node", anchor["plot_node_id"])
        return f"Plot point “{n.name}”" if n else None
    return None


def _stages_of(canon: Canon, power_id: str) -> list[Rec]:
    rows = [r for (t, _), r in canon.records.items() if t == "progression_stage" and r.data.get("character_power_id") == power_id]
    return sorted(rows, key=lambda r: (_int(r.data.get("order")), r.key))


def _system_card(canon: Canon, rec: Rec) -> list[str]:
    d = rec.data
    lines = [f"Kind: {d['kind']}"] if isinstance(d.get("kind"), str) else []
    for f, label in (("source", "Source"), ("rules", "Rules"), ("costs", "Costs"), ("limitations", "Limitations"),
                     ("visual_tells", "Visual tells")):
        val = _value(d.get(f))
        if val:
            lines.append(f"{label}: {_clip(val, 1200)}")
    tiers = _tiers(rec)
    names = {str(t.get("id")): str(t.get("name") or "").strip() for t in tiers}
    if any(names.values()):
        lines.append("Tiers: " + " → ".join(n for n in names.values() if n))
    abilities = []
    for a in d.get("abilities") or []:
        if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip():
            tier = names.get(str(a.get("tier_id"))) if a.get("tier_id") else None
            abilities.append(a["name"].strip() + (f" ({tier})" if tier else ""))
    if abilities:
        lines.append("Abilities: " + ", ".join(abilities[:40]))
    stats = _value(d.get("stat_names"))
    if stats:
        lines.append(f"Stats: {stats}")
    return lines


def _stage_card(canon: Canon, rec: Rec) -> tuple[str, list[str]]:
    d = rec.data
    power = canon.character_powers.get(str(d.get("character_power_id")), {})
    who = canon.record("character", str(power.get("character_id")))
    system = canon.record("power_system", str(power.get("system_id")))
    lines = []
    if system:
        lines.append(f"System: {system.name}")
    tier = next((t for t in _tiers(system) if t.get("id") == d.get("tier_id")), None) if d.get("tier_id") else None
    if tier and isinstance(tier.get("name"), str) and tier["name"].strip():
        lines.append(f"Tier: {tier['name'].strip()}")
    lines.append(f"Order: {_int(d.get('order'), 0)}")
    at = _anchor_label(canon, d.get("anchor"))
    if at:
        lines.append(f"From: {at}")
    abilities = _named(system.data.get("abilities") if system else None)
    unlocked = [abilities[a] for a in d.get("ability_ids") or [] if isinstance(a, str) and a in abilities]
    if unlocked:
        lines.append("Unlocks: " + ", ".join(unlocked))
    level = d.get("power_level")
    if isinstance(level, (int, float)) and not isinstance(level, bool):
        lines.append(f"Power level: {level:g}")
    stats = d.get("stats")
    if isinstance(stats, dict):
        shown = [f"{k} {v:g}" for k, v in stats.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if shown:
            lines.append("Stats: " + ", ".join(shown))
    notes = _value(d.get("notes"))
    if notes:
        lines.append(f"Notes: {_clip(notes, 1200)}")
    return (f"{who.name} · {rec.name}" if who else rec.name), lines


def _progression(canon: Canon, character_id: str) -> list[str]:
    out = []
    for pid, power in sorted(canon.character_powers.items()):
        if power.get("character_id") != character_id:
            continue
        system = canon.record("power_system", str(power.get("system_id")))
        names = [s.name for s in _stages_of(canon, pid)]
        if names:
            out.append(f"Progression{f' ({system.name})' if system else ''}: {' → '.join(names)}")
    return out


def _holder_name(canon: Canon, entry: dict[str, Any]) -> str:
    kind = entry.get("holder_type")
    if kind == "unknown" or not isinstance(entry.get("holder_id"), str):
        note = entry.get("note")
        return note.strip() if isinstance(note, str) and note.strip() else "Unknown"
    rec = canon.record(kind if kind in ("character", "faction", "location") else "character", entry["holder_id"])
    return rec.name if rec else "Removed"


def _custody(rec: Rec) -> list[dict[str, Any]]:
    """Branch ``custodyOf``: the chain, or a Phase 09 ``holder_id`` read as a one-entry chain"""
    chain = [e for e in rec.data.get("custody") or [] if isinstance(e, dict)]
    if chain:
        return chain
    held = rec.data.get("holder_id")
    return [{"holder_type": "character", "holder_id": held}] if isinstance(held, str) and held else []


def _entry_from(canon: Canon, entry: dict[str, Any]) -> str | None:
    for f, k in (("from_event_id", "event_id"), ("from_scene_id", "scene_id"), ("from_plot_node_id", "plot_node_id")):
        if isinstance(entry.get(f), str):
            return _anchor_label(canon, {k: entry[f]})
    return None


def _item_lines(canon: Canon, rec: Rec) -> list[str]:
    """Phase 14 Stage 3 (Branch ContextBuilder ``itemLines``): only what the item has; a Phase 09 artifact adds
    nothing but who holds it."""
    d = rec.data
    lines = []
    if d.get("category") in _ITEM_CATEGORIES:
        lines.append(f"Category: {_ITEM_CATEGORIES[d['category']]}")
    for f, label in (("properties", "Properties"), ("drawbacks", "Drawbacks"), ("origin", "Origin")):
        val = _value(d.get(f))
        if val:
            lines.append(f"{label}: {_clip(val, 1200)}")
    system = canon.record("power_system", str(d.get("system_id"))) if d.get("system_id") else None
    if system:
        tier = next((t for t in _tiers(system) if t.get("id") == d.get("tier_id")), None) if d.get("tier_id") else None
        grade = tier.get("name").strip() if tier and isinstance(tier.get("name"), str) and tier["name"].strip() else ""
        lines.append(f"Item rules: {system.name}{f' · {grade}' if grade else ''}")
        abilities = _named(system.data.get("abilities"))
        grants = [abilities[a] for a in d.get("ability_ids") or [] if isinstance(a, str) and a in abilities]
        if grants:
            lines.append("Grants: " + ", ".join(grants))
    stats = d.get("stats")
    if isinstance(stats, dict):
        shown = [f"{k} {v:g}" for k, v in stats.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if shown:
            lines.append("Stats: " + ", ".join(shown))
    place = canon.record("location", str(d.get("location_id"))) if d.get("location_id") else None
    if place:
        lines.append(f"Kept at: {place.name}")
    chain = _custody(rec)
    if chain:
        last = chain[-1]
        lines.append("Held by: " + ("no one" if last.get("until_event_id")
                                    else _holder_name(canon, last)))
    if len(chain) > 1 or (chain and rec.data.get("custody")):
        steps = []
        for e in chain[:40]:
            at = _entry_from(canon, e)
            steps.append(_holder_name(canon, e) + (f" (from {at})" if at else ""))
        lines.append("Custody: " + " → ".join(steps))
    return lines


def _faction_lines(canon: Canon, rec: Rec) -> list[str]:
    members = [canon.record("character", m) for m in rec.data.get("member_ids") or [] if isinstance(m, str)]
    names = [m.name for m in members if m]
    return ["Members: " + ", ".join(names[:40])] if names else []


def _lore_card(canon: Canon, rec: Rec) -> list[str]:
    """Phase 14 Stage 4: "Lore section: Mara · History", the record it is about, and its text (links read as words)."""
    d = rec.data
    about = canon.record(str(d.get("entity_type")), str(d.get("entity_id")))
    heading = _value(d.get("heading")) or "Notes"
    lines = [f"Lore section: {about.name + ' · ' if about else ''}{heading}"]
    if about:
        lines.append(f"About: {contract.entity_noun(about.entity_type)} {about.name}")
    body = _value(d.get("body"))
    if body:
        lines.append(f"Section: {_clip(_LINK.sub(_link_words, body), LORE_CARD_MAX)}")
    return lines


_LINK = re.compile(r"\[\[([^\[\]\n]{1,200})\]\]")


def _link_words(m: re.Match[str]) -> str:
    """A [[link]] as the words it shows: its |shown text, or the name without its kind and #id"""
    inner = m.group(1)
    target, bar, shown = inner.partition("|")
    if bar and shown.strip():
        return shown.strip()
    name = re.sub(r"\s#[a-z0-9]{4,}$", "", target.strip(), flags=re.I)
    kind, colon, rest = name.partition(":")
    if colon and kind.strip().lower() in ("character", "power", "item", "faction", "world", "location", "event", "chapter"):
        name = rest.strip()
    return name


def render_card(canon: Canon, rec: Rec) -> str:
    """``"{Entity noun}: {name}\\n{label}: {value}…"`` from human-meaningful fields only."""
    if rec.entity_type in _POWER_NOUNS:
        name, body = (_stage_card(canon, rec) if rec.entity_type == "progression_stage"
                      else (rec.name, _system_card(canon, rec)))
        lines = [f"{_POWER_NOUNS[rec.entity_type]}: {name}", *body]
        key = rec.data.get("image_asset_key")
        described = canon.image_descriptions.get(key) if isinstance(key, str) else None
        if described:
            lines.append(f"{APPEARANCE}: {_clip(described, 600)}")
        return "\n".join(lines)
    if rec.entity_type == "lore_section":
        return "\n".join(_lore_card(canon, rec))
    lines = [f"{contract.entity_noun(rec.entity_type)}: {rec.name}"]
    seen = {"name", "title"}
    if rec.entity_type == "relationship":
        a = canon.record("character", str(rec.data.get("subject_id")))
        b = canon.record("character", str(rec.data.get("object_id")))
        if a or b:
            lines.append(f"Between: {a.name if a else '?'} and {b.name if b else '?'}")
    if rec.table == "manuscript_scenes":
        # Titles, status and summaries only: never prose. (Status makes a scene
        # becoming `completed` a card change, which background reviews watch.)
        if isinstance(rec.data.get("status"), str):
            lines.append(f"Status: {rec.data['status']}")
        for f, label in _EXTRA_FIELDS["manuscript_scene"]:
            val = _value(rec.data.get(f))
            if val:
                lines.append(f"{label}: {val}")
                break
        return "\n".join(lines)
    allow = contract.contract()["field_allowlist"].get(rec.entity_type, {})
    for f, label in _EXTRA_FIELDS.get(rec.entity_type, []):
        val = _value(rec.data.get(f))
        if val and f not in seen:
            lines.append(f"{label}: {val}")
            seen.add(f)
    for f, spec in allow.items():
        if f in seen or f in _NOT_ON_CARDS or spec.get("kind") not in ("text", "enum", "tags"):
            continue
        head, _, tail = f.partition(".")
        raw = rec.data.get(head)
        val = _value(raw.get(tail) if tail and isinstance(raw, dict) else raw)
        if val:
            lines.append(f"{spec.get('label', f)}: {val}")
            seen.add(f)
    # Branch Gallery (schema 13): the approved description of the record's primary image
    key = rec.data.get("image_asset_key")
    described = canon.image_descriptions.get(key) if isinstance(key, str) else None
    if described:
        lines.append(f"{APPEARANCE}: {_clip(described, 600)}")
    # Phase 14 Stage 3: an item's category, rules, holder and chain of custody; a faction's members
    if rec.entity_type == "artifact":
        lines.extend(_item_lines(canon, rec))
    elif rec.entity_type == "faction":
        lines.extend(_faction_lines(canon, rec))
    # Phase 14 Stage 2: a character's stage ladder, per system (Powers on only)
    if rec.entity_type == "character" and canon.character_powers:
        lines.extend(_progression(canon, rec.key))
    return "\n".join(lines)
