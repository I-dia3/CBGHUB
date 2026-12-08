"""Phase 05 operations (spec §6, §9.3): check-config, the smoke command (incl. the
Phase 04 deferred speech benchmark and image check) and the backup → restore drill."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys

import httpx
import pytest
from sqlalchemy import make_url

from app.ai.embedder import HttpEmbedder
from app.ai.speech import HttpTts
from app.ops import checks, smoke
from tests.ai_helpers import story, synced_indexed
from tests.conftest import APP_URL, OWNER_URL, REPO_DIR, SERVER_DIR, WEBHOOK_SECRET
from tests.helpers import PASSWORD, verified_user


async def test_check_config_offline(ctx):
    results = {c.name: c for c in await checks.run(ctx)}
    assert results["database"].result == checks.PASS and "head 0005" in results["database"].detail
    assert results["blob store"].result == checks.PASS
    for name in ("embeddings", "speech (tts)", "chat upstream", "images", "stripe", "smtp"):
        assert results[name].result == checks.SKIP, name
    out = checks.render(list(results.values()))
    assert "0 failed" in out and WEBHOOK_SECRET not in out and "22" * 32 not in out


async def test_check_config_embedding_model_must_be_the_active_row(ctx):
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0] * ctx.settings.cbg_embed_dims}]})

    # The configured id is the migration's active row: the live call runs and passes
    ctx.embedder = HttpEmbedder(ctx.settings, transport=httpx.MockTransport(handler))
    ok = {c.name: c for c in await checks.run(ctx)}["embeddings"]
    assert ok.result == checks.PASS and ctx.settings.cbg_embed_model_id in ok.detail and len(calls) == 1
    # A model id nobody registered: indexing would break on the foreign key, so check-config fails first
    unregistered = ctx.settings.model_copy(update={"cbg_embed_model_id": "qwen3-embed-8b@1024"})
    ctx.embedder = HttpEmbedder(unregistered, transport=httpx.MockTransport(handler))
    bad = {c.name: c for c in await checks.run(ctx)}["embeddings"]
    assert bad.result == checks.FAIL and len(calls) == 1
    assert "qwen3-embed-8b@1024 is not the active embedding model" in bad.detail
    assert ctx.settings.cbg_embed_model_id in bad.detail  # names the row that is active


async def test_check_config_speech_service(ctx):
    ctx.tts = HttpTts(ctx.settings)
    voices = [{"id": v} for v in ctx.settings.tts_voices]

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"voices": voices})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        ok = {c.name: c for c in await checks.run(ctx, http)}["speech (tts)"]
    assert ok.result == checks.PASS and f"{len(voices)} voices" in ok.detail
    voices = voices[3:]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        bad = {c.name: c for c in await checks.run(ctx, http)}["speech (tts)"]
    assert bad.result == checks.FAIL and "missing curated voices" in bad.detail


class Hosts(httpx.AsyncBaseTransport):
    def __init__(self, routes: dict[str, httpx.AsyncBaseTransport]) -> None:
        self.routes = routes

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self.routes[request.url.host].handle_async_request(request)


def site_handler(req: httpx.Request) -> httpx.Response:
    csp = "default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'"
    return httpx.Response(200, text="<!doctype html><title>CreateBeGreat</title>", headers={"Content-Security-Policy": csp})


async def test_smoke_against_the_app(app, client, ctx):
    body = await verified_user(client, ctx)
    transport = Hosts({"cbg.localhost": httpx.MockTransport(site_handler), "api.cbg.localhost": httpx.ASGITransport(app=app)})
    report = await smoke.run("https://cbg.localhost", "https://api.cbg.localhost", email=body["user"]["email"],
                             password=PASSWORD, tts=True, image=True, transport=transport)
    got = {name: (ok, detail) for name, ok, detail in report.results}
    for name in ("landing page", "legal terms", "legal ip-charter", "api health", "app catalogue", "sign in", "entitled",
                 "sync quota", "billing status", "tts reader 1", "tts reader 2", "live image"):
        assert got[name][0], (name, got[name])
    # The test stack serves docs and test hooks: the smoke test catches that (prod must not).
    assert got["hidden /docs"][0] is False and got["hidden /__test__/clock"][0] is False
    assert "x real time" in got["tts reader 1"][1] and "metadata stripped" in got["live image"][1]
    assert PASSWORD not in report.render()


def test_wav_seconds():
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\x00\x00" * 36000)
    assert smoke.wav_seconds(buf.getvalue()) == pytest.approx(1.5)
    assert smoke.wav_seconds(b"ID3not-a-wav") == 0.0


TOOLS = ("pg_dump", "pg_restore", "psql", "restic")


@pytest.mark.skipif(not all(shutil.which(t) for t in TOOLS), reason="needs pg_dump/pg_restore/psql 16 and restic")
async def test_backup_and_restore_drill(client, desktop_http, ctx, tmp_path):
    await synced_indexed(client, desktop_http, ctx, story())  # real vault blobs + audit entries
    app_url, owner_url = make_url(APP_URL), make_url(OWNER_URL)
    hostport = f"{owner_url.host}:{owner_url.port or 5432}"
    owner_libpq = f"postgresql://cbg_owner:{owner_url.password}@{hostport}/{owner_url.database}"
    env = {
        **os.environ,
        "RESTIC_REPOSITORY": str(tmp_path / "repo"),
        "RESTIC_PASSWORD": "drill-test-password",
        "BLOB_DIR": str(tmp_path / "blobs"),
        "PG_DUMP_CMD": f"pg_dump --format=custom '{owner_libpq}'",
        "CBG_BACKUP_HOST": "pytest",
    }

    def run(script: str, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["sh", str(REPO_DIR / "infra" / "ops" / script)], env={**env, **extra}, cwd=REPO_DIR,
                              capture_output=True, text=True, timeout=300, check=False)

    b = await asyncio.to_thread(run, "backup.sh", {})
    assert b.returncode == 0, b.stdout + b.stderr
    assert "backup: OK" in b.stdout
    s = ctx.settings
    drill = {
        "DRILL_PG_ADMIN": os.environ.get("CBG_DRILL_ADMIN_URL", f"postgresql://postgres:postgres_test@{hostport}/postgres"),
        "DRILL_HOSTPORT": hostport,
        "DRILL_OWNER_PASSWORD": str(owner_url.password),
        "DRILL_APP_PASSWORD": str(app_url.password),
        "DRILL_DB": "cbg_drill_pytest",
        "SERVER_DIR": str(SERVER_DIR),
        "PYTHON": sys.executable,
        "CBG_ENV": "test",
        "CBG_KEK": s.cbg_kek,
        "CBG_KEK_ID": s.cbg_kek_id,
    }
    r = await asyncio.to_thread(run, "restore-drill.sh", drill)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "vault-check: OK" in r.stdout and "restore drill: PASS" in r.stdout
    assert "users=1" in r.stdout and "projects=1" in r.stdout
