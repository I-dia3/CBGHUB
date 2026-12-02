"""Phase 04 speech (spec §3, §9.2): OpenAI shape, voices, sealed sentence cache,
eviction, isolation, concurrency gate, scene script and cast, entitlement and
fair use — offline with the deterministic fake TTS."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from pathlib import Path

import branch_core
import pytest
from sqlalchemy import text

from app.ai import audits
from app.ai.speech import FakeTts
from app.services import admin
from app.services.audit import Actor, RequestMeta
from tests.ai_helpers import MARA, S1, S2, TOBIN, desktop_user, owner_rows, story, synced_indexed
from tests.conftest import make_client
from tests.helpers import get_user

SENTINEL = "ARMADILLO-SENTINEL-VOICE-4471"


def speech(sc, **body):  # noqa: ANN001, ANN003, ANN201
    return sc.call("POST", "/api/v1/audio/speech", json={"model": "cbg-voice", "voice": "af_heart", **body})


async def test_speech_shape_formats_and_validation(client, desktop_http, ctx):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    r = await speech(sc, input="The bridge held.")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg" and r.content.startswith(b"ID3")
    assert r.headers["x-cbg-cache"] == "miss"
    r2 = await speech(sc, input="The bridge held.")
    assert r2.headers["x-cbg-cache"] == "hit" and r2.content == r.content
    assert len(ctx.tts.calls) == 1
    wav = await speech(sc, input="The bridge held.", response_format="wav")
    assert wav.headers["content-type"] == "audio/wav" and wav.content.startswith(b"RIFF")
    assert (await speech(sc, input="Blend.", voice="af_heart+bf_emma")).status_code == 200
    assert (await speech(sc, input="OpenAI name.", voice="alloy")).status_code == 200
    assert ctx.tts.calls[-1]["voice"] == "af_alloy"
    alias = await sc.call("POST", "/api/v1/ai/openai/v1/audio/speech", json={"model": "tts-1", "input": "Alias.",
                                                                           "voice": "nova"})
    assert alias.status_code == 200
    for bad in ({"voice": "xx_nobody"}, {"voice": "af_heart+bf_emma+am_adam"}, {"speed": 3}, {"input": ""},
                {"input": "x" * 4097}, {"model": "gpt-4o-mini-tts"}, {"response_format": "aac"}):
        r = await sc.call("POST", "/api/v1/audio/speech", json={"model": "cbg-voice", "voice": "af_heart",
                                                               "input": "ok", **bad})
        assert r.status_code == 400 and r.json()["code"] == "unsupported_request", bad


async def test_edit_rerenders_only_changed_sentences(client, desktop_http, ctx):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    first = ["Mara waited.", "The bridge held.", "Dawn came grey."]
    for s in first:
        await speech(sc, input=s)
    assert len(ctx.tts.calls) == 3
    for s in ["Mara waited.", "The bridge barely held.", "Dawn came grey."]:
        await speech(sc, input=s)
    assert len(ctx.tts.calls) == 4  # only the edited sentence


async def test_cache_sealed_isolated_and_evicted(app, client, desktop_http, ctx, owner_engine, tmp_path, clock):
    uid, d, sc = await desktop_user(client, desktop_http, ctx)
    r = await speech(sc, input=f"{SENTINEL} spoke softly.")
    rows = await owner_rows(owner_engine, "SELECT encode(cache_key, 'hex'), object_key, voice FROM audio_cache")
    assert len(rows) == 1 and SENTINEL.lower() not in str(rows).lower()
    blob = next(p for p in Path(tmp_path / "blobs").rglob("*") if p.is_file() and "audio" in str(p))
    raw = blob.read_bytes()
    assert raw.startswith(b"CBGA1") and r.content not in raw  # sealed at rest
    # Another user: same sentence is a miss (no cross-user cache), and RLS hides the row.
    async with make_client(app, "https://api.cbg.localhost", "https://cbg.localhost") as other:
        _, _, sc_b = await desktop_user(other, desktop_http, ctx)
    assert (await speech(sc_b, input=f"{SENTINEL} spoke softly.")).headers["x-cbg-cache"] == "miss"
    # LRU beyond the per-user cap.
    ctx.settings.cbg_tts_cache_bytes = 2 * len(raw) + 10
    for i in range(4):
        clock.advance(timedelta(seconds=1))
        await speech(sc, input=f"Sentence number {i} of the scene.")
    n = (await owner_rows(owner_engine, "SELECT count(*) FROM audio_cache WHERE user_id = CAST(:u AS uuid)",
                          u=uid))[0][0]
    assert n <= 3
    # 60 days since last use → gone at the next housekeeping.
    ctx.settings.cbg_tts_cache_bytes = 10**9
    clock.advance(timedelta(days=61))
    await audits.housekeeping(ctx)
    assert (await owner_rows(owner_engine, "SELECT count(*) FROM audio_cache"))[0][0] == 0


async def test_concurrency_gate_returns_503(client, desktop_http, ctx):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    release = asyncio.Event()

    class Slow(FakeTts):
        async def speech(self, voice, text, fmt, speed):  # noqa: ANN001, ANN202
            await release.wait()
            return await super().speech(voice, text, fmt, speed)

    ctx.tts = Slow()
    ctx.settings.cbg_tts_concurrency = 1
    ctx.settings.cbg_tts_queue_wait_seconds = 0.05
    first = asyncio.create_task(speech(sc, input="One sentence."))
    await asyncio.sleep(0.02)
    second = await speech(sc, input="Another sentence.")
    assert second.status_code == 503 and second.json()["code"] == "ai_unavailable"
    release.set()
    assert (await first).status_code == 200


async def test_voices_and_preview(client, desktop_http, ctx):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    v = (await sc.call("GET", "/api/v1/audio/voices")).json()["voices"]
    assert {"id": "af_heart", "label": "Heart", "language": "en-US", "gender": "female"} in v
    assert len(v) == len(ctx.settings.tts_voices)
    p = await sc.call("GET", "/api/v1/audio/voices/bm_george/preview")
    assert p.status_code == 200 and p.content.startswith(b"ID3")
    calls = len(ctx.tts.calls)
    await sc.call("GET", "/api/v1/audio/voices/bm_george/preview")
    assert len(ctx.tts.calls) == calls  # cached for everyone
    assert (await sc.call("GET", "/api/v1/audio/voices/nobody/preview")).status_code == 404


DIALOGUE = "“Stay close,” Tobin said.\n\nMara frowned. “I always do.”\n\nThe wind rose."


async def test_scene_script_with_request_and_synced_cast(client, desktop_http, ctx):
    data = story({S2: DIALOGUE}, voice_cast={"narrator": "bm_george", "unattributed": "af_sky",
                                             "characters": {MARA: "bf_lily"}})
    _, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    r = await sc.call("POST", "/api/v1/audio/script", json={"project_id": sc.project_id, "scene_id": S2})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["narrator"] == "bm_george" and body["revision"] == 1
    segs = [(x["kind"], branch_core.utf16_slice(DIALOGUE, x["start"], x["end"]), x["speaker"], x["voice"])
            for x in body["segments"]]
    tobin_voice = segs[0][3]
    assert segs == [
        ("dialogue", "“Stay close,”", TOBIN, tobin_voice),
        ("narration", "Tobin said.", None, "bm_george"),
        ("narration", "Mara frowned.", None, "bm_george"),
        ("dialogue", "“I always do.”", MARA, "bf_lily"),
        ("narration", "The wind rose.", None, "bm_george"),
    ]
    assert tobin_voice not in ("bm_george", "af_sky")  # a stable default distinct from narrator/unattributed
    # The request cast wins over the synced one.
    r = await sc.call("POST", "/api/v1/audio/script", json={
        "project_id": sc.project_id, "scene_id": S2, "cast": {"narrator": "af_heart", "characters": {TOBIN: "am_adam"}}})
    first = r.json()["segments"][0]
    assert r.json()["narrator"] == "af_heart" and first["voice"] == "am_adam"
    assert (await sc.call("POST", "/api/v1/audio/script", json={"project_id": sc.project_id,
                                                               "scene_id": "mscene_nope"})).status_code == 404
    await sc.call("PATCH", f"/api/v1/sync/projects/{sc.project_id}", json={"ai_index": False})
    r = await sc.call("POST", "/api/v1/audio/script", json={"project_id": sc.project_id, "scene_id": S2})
    assert r.status_code == 409 and r.json()["code"] == "ai_excluded"


async def test_entitlement_kill_switch_and_fair_use(client, desktop_http, ctx, owner_engine):
    uid, _, sc = await desktop_user(client, desktop_http, ctx)
    assert (await speech(sc, input="Cached line.")).status_code == 200
    ctx.settings.cbg_tts_burst_chars = 40
    long = "x" * 39
    assert (await speech(sc, input=long + "a")).status_code == 200
    r = await speech(sc, input=long + "b")
    assert r.status_code == 429 and set(r.json()) == {"code", "message", "retry_after"}
    assert (await speech(sc, input="Cached line.")).headers["x-cbg-cache"] == "hit"  # cache hits are free
    ctx.settings.cbg_tts_enabled = False
    assert (await speech(sc, input="Cached line.")).status_code == 503
    ctx.settings.cbg_tts_enabled = True
    u = await get_user(ctx, uid)
    async with ctx.sessionmaker() as s:
        await admin.change_status(ctx, s, Actor(None, "cli:pytest", "super_admin"), user_id=u.id, action="pause",
                                  reason="pytest staff reason", expected_version=u.version, meta=RequestMeta())
    r = await speech(sc, input="Cached line.")
    assert r.status_code == 403 and r.json()["code"] == "paused"  # cached audio too (D4-8)
    usage = dict((await owner_rows(owner_engine, "SELECT feature, characters FROM ai_usage")))
    assert usage["speech"] == len("Cached line.") + 40


async def test_speech_privacy_and_project_purge(client, desktop_http, ctx, owner_engine, caplog):
    caplog.set_level(logging.DEBUG)
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    r = await speech(sc, input=f"{SENTINEL} reads aloud.", project_id=sc.project_id)
    assert r.status_code == 200
    assert SENTINEL not in caplog.text
    for table in ("audio_cache", "ai_usage", "admin_audit_logs"):
        dump = await owner_rows(owner_engine, f"SELECT CAST(t AS text) FROM {table} t")
        assert all(SENTINEL not in row[0] for row in dump), table
    await sc.call("DELETE", f"/api/v1/sync/projects/{sc.project_id}", headers={"If-Match": str(sc.base)})
    assert (await owner_rows(owner_engine, "SELECT count(*) FROM audio_cache"))[0][0] == 0


@pytest.mark.parametrize("bad", ["not-a-uuid", "00000000-0000-0000-0000-000000000000"])
async def test_speech_project_must_be_own(client, desktop_http, ctx, bad):
    _, _, sc = await desktop_user(client, desktop_http, ctx)
    r = await speech(sc, input="Hello.", project_id=bad)
    assert r.status_code in (400, 404)


async def test_wipe_reset_tables(owner_engine):
    async with owner_engine.connect() as c:
        rls = dict((await c.execute(text(
            "SELECT relname, relrowsecurity FROM pg_class WHERE relname IN ('audio_cache', 'ai_results')"))).all())
    assert rls == {"audio_cache": True, "ai_results": True}
