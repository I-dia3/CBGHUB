"""Phase 03 test helpers: Branch projects with chosen prose, memory and profile,
built from the real Branch fixtures; a synced-and-indexed setup; DB snapshots."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import branch_core
from sqlalchemy import text

from app.ai import indexer
from app.context import AppContext
from tests.helpers import Desktop, SyncClient, branch_files, build_branch, fixture_bytes, verified_user

STORY = "story-schema11.branch"
UNIVERSE = "universe-v2.branch"
STORY_ID = "story_1796181406764_ph9cfg5f0c8"
S1 = "mscene_1796181406775_wym72plwm5n"  # Crossing (ch 1, scene 1)
S2 = "mscene_1796181406776_n9ek6g01sn"  # Ambush (ch 1, scene 2)
S3 = "mscene_1796181406777_t9dav4a7j9g"  # Morning (ch 2, scene 1)
MARA = "char_1796181406770_tf19ig9xpj9"
TOBIN = "char_1796181406770_hrirap24nws"
NODE_CROSSING = "node_1796181406773_8mw68w5bdf4"
WORLD = "world_1796181406769_ux5xr9sk30o"

U_BOOK1 = "story_1796181406850_rk3eycge0eq"
U_BOOK2 = "story_1796181406869_qy2amip5ez"
U_S1 = "mscene_1796181406862_qwfe26turmr"
U_B2_SCENE = "mscene_1796181406900_bookTwoA"
U_B2_CHAPTER = "chapter_1796181406900_bookTwo"

S1_PROSE = "Mara’s hands shook — not from cold.\nShe waited.\n\nThe bridge held. *Barely.*"


def paragraphs(topic: str, n: int, seed: int = 0) -> str:
    words = ["river", "stone", "lantern", "harbour", "orchard", "winter", "market", "tower", "salt", "ember"]
    out = []
    for i in range(n):
        filler = " ".join(words[(seed + i + j) % len(words)] for j in range(40))
        out.append(f"{topic} {filler}. The light moved across the {words[(seed + i) % len(words)]}.")
    return "\n\n".join(out)


def patch(data: bytes, *, save: str = "save_t", files: dict[str, bytes | None] | None = None,
          json_edits: dict[str, Callable[[dict[str, Any]], None]] | None = None) -> bytes:
    """A Branch-like save: replaced/removed files and in-place JSON edits."""
    out = branch_files(data)
    for path, content in (files or {}).items():
        if content is None:
            out.pop(path, None)
        else:
            out[path] = content
    for path, fn in (json_edits or {}).items():
        doc = json.loads(out[path])
        fn(doc)
        out[path] = json.dumps(doc, indent=2, sort_keys=True).encode()
    manifest = json.loads(out["manifest.json"])
    manifest["save_id"] = save
    out["manifest.json"] = json.dumps(manifest, indent=2, sort_keys=True).encode()
    return build_branch(out)


def story(prose: dict[str, str] | None = None, *, save: str = "save_t", memory: dict[str, Any] | None = None,
          profile: dict[str, Any] | None = None, char_patch: dict[str, Any] | None = None,
          statuses: dict[str, str] | None = None, voice_cast: dict[str, Any] | None = None) -> bytes:
    files = {f"manuscript/{sid}.txt": t.encode() for sid, t in (prose or {}).items()}
    edits: dict[str, Callable[[dict[str, Any]], None]] = {}

    def story_edit(doc: dict[str, Any]) -> None:
        if memory is not None:
            doc["tables"]["assistant_memory"] = {STORY_ID: {"story_id": STORY_ID, "asked": {}, **memory}}
        if char_patch:
            doc["tables"]["characters"][MARA].update(char_patch)
        for sid, st in (statuses or {}).items():
            doc["tables"]["manuscript_scenes"][sid]["status"] = st
        if voice_cast is not None:
            doc["tables"]["voice_casts"] = {STORY_ID: {"id": STORY_ID, "story_id": STORY_ID, **voice_cast}}

    if memory is not None or char_patch or statuses or voice_cast is not None:
        edits["data/story.json"] = story_edit
    if profile is not None:
        edits["data/writer-profile.json"] = lambda d: d.update(profile)
    return patch(fixture_bytes(STORY), save=save, files=files, json_edits=edits)


def universe(book1: str, book2: str, *, save: str = "save_u") -> bytes:
    """The universe fixture with a scene in Book 2 as well (setup → payoff across books)."""

    def book2_edit(doc: dict[str, Any]) -> None:
        t = doc["tables"]
        base = {"created_at": "2026-12-02T03:16:46.900Z", "created_by": "creator",
                "last_updated_at": "2026-12-02T03:16:46.900Z", "last_updated_by": "creator", "story_id": U_BOOK2}
        t["manuscript_chapters"] = {U_B2_CHAPTER: {**base, "id": U_B2_CHAPTER, "title": "Return", "sequence_order": 1,
                                                   "plot_node_id": None}}
        t["manuscript_scenes"] = {U_B2_SCENE: {**base, "id": U_B2_SCENE, "chapter_id": U_B2_CHAPTER, "title": "Payoff",
                                               "sequence_order": 1, "plot_node_id": None, "status": "draft",
                                               "word_count": 20, "last_written_at": "2026-12-02T03:16:46.900Z"}}

    return patch(
        fixture_bytes(UNIVERSE), save=save,
        files={f"manuscript/{U_S1}.txt": book1.encode(), f"manuscript/{U_B2_SCENE}.txt": book2.encode()},
        json_edits={f"stories/{U_BOOK2}.json": book2_edit},
    )


async def desktop_user(client, desktop_http, ctx, **kw) -> tuple[str, Desktop, SyncClient]:  # noqa: ANN001
    body = await verified_user(client, ctx, **kw)
    d = Desktop()
    assert (await d.link(client, desktop_http)).status_code == 200
    return body["user"]["id"], d, SyncClient(desktop_http, token=d.access_token)


async def synced_indexed(client, desktop_http, ctx: AppContext, data: bytes, **kw):  # noqa: ANN001, ANN201
    uid, d, sc = await desktop_user(client, desktop_http, ctx, **kw)
    assert (await sc.create(data)).status_code == 201
    r = await sc.push(data)
    assert r.status_code == 201, r.text
    assert await indexer.run_pending(ctx, ctx.embedder) >= 1
    return uid, d, sc


async def push_and_index(ctx: AppContext, sc: SyncClient, data: bytes) -> int:
    r = await sc.push(data)
    assert r.status_code == 201, r.text
    await indexer.run_pending(ctx, ctx.embedder)
    return r.json()["revision"]


def ai(sc: SyncClient) -> Callable[..., Any]:
    async def call(method: str, path: str, **kw: Any):  # noqa: ANN202
        return await sc.call(method, f"/api/v1/ai{path}", **kw)

    return call


async def owner_rows(owner, sql: str, **params: Any) -> list[Any]:  # noqa: ANN001
    async with owner.connect() as c:
        return list((await c.execute(text(sql), params)).all())


async def index_snapshot(owner, project_id: str) -> set[tuple[Any, ...]]:  # noqa: ANN001
    rows = await owner_rows(
        owner,
        "SELECT source_key, chunk_index, char_start, char_end, encode(text_sha256, 'hex'), CAST(embedding AS text) "
        "FROM rag_chunks WHERE project_id = CAST(:p AS uuid)",
        p=project_id,
    )
    return {tuple(r) for r in rows}


def utf16_slice(s: str, a: int, b: int) -> str:
    return branch_core.utf16_slice(s, a, b)
