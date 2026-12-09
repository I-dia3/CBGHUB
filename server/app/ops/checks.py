"""``python -m app.cli check-config`` (spec §6.1.5): the production guard (already run
when Settings load) plus reachability of every dependency. Prints a pass/fail
table; never prints a secret, a URL credential or a response body."""

from __future__ import annotations

import asyncio
import secrets
import smtplib
from dataclasses import dataclass
from typing import Any

import httpx
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.ai.embedder import FakeEmbedder
from app.ai.images import FakeImages
from app.ai.speech import FakeTts
from app.ai.upstream import CassetteUpstream
from app.context import AppContext
from app.services.stripe_client import BillingUnavailable, FakeStripe

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    result: str
    detail: str


def _alembic_head() -> str:
    from pathlib import Path

    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    return ScriptDirectory.from_config(cfg).get_current_head() or ""


async def run(ctx: AppContext, http: httpx.AsyncClient | None = None) -> list[Check]:
    s = ctx.settings
    out: list[Check] = [Check("settings", PASS, f"env={s.cbg_env}; production guard passed" if s.cbg_env == "prod"
                              else f"env={s.cbg_env}")]
    client = http or httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0))

    async def check(name: str, fn: Any) -> None:
        try:
            result, detail = await fn()
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            result, detail = FAIL, type(exc).__name__
        out.append(Check(name, result, detail))

    async def database() -> tuple[str, str]:
        async with ctx.engine.connect() as c:  # the app role connects …
            await c.execute(text("SELECT 1"))
        owner = create_async_engine(s.migration_database_url)  # … and the owner sees the schema version
        try:
            async with owner.connect() as c:
                version = (await c.execute(text("SELECT version_num FROM alembic_version"))).scalar()
        finally:
            await owner.dispose()
        head = _alembic_head()
        return (PASS, f"schema at head {head}") if version == head else (FAIL, f"schema {version}, head {head}")

    async def blobs() -> tuple[str, str]:
        key = f"healthcheck/{secrets.token_hex(8)}"
        await ctx.blob_store.put(key, b"ok")
        ok = await ctx.blob_store.get(key) == b"ok"
        await ctx.blob_store.delete(key)
        return (PASS, f"{s.cbg_blob_store} store read/write") if ok else (FAIL, "read back mismatch")

    async def embedder() -> tuple[str, str]:
        # Indexed chunks reference embedding_models: the configured model must be the one active row,
        # or every index job fails (switching models is a RUNBOOK step, not automatic).
        model_id = ctx.embedder.model_id
        async with ctx.engine.connect() as c:
            active = list((await c.execute(text("SELECT id FROM embedding_models WHERE status = 'active'"))).scalars())
        if active != [model_id]:
            return FAIL, f"{model_id} is not the active embedding model (active: {', '.join(active) or 'none'})"
        if isinstance(ctx.embedder, FakeEmbedder):
            return SKIP, "fake embedder (tests only)"
        vec = await ctx.embedder.embed_query("ping")
        return (PASS, f"{len(vec)}-d vectors, {model_id}") if len(vec) == s.cbg_embed_dims else (FAIL, "wrong dimension")

    async def tts() -> tuple[str, str]:
        if not s.cbg_tts_enabled:
            return SKIP, "disabled"
        if isinstance(ctx.tts, FakeTts):
            return SKIP, "fake speech (tests only)"
        r = await client.get(s.cbg_tts_base_url.rstrip("/") + "/audio/voices")
        served = {v["id"] if isinstance(v, dict) else v for v in r.json().get("voices", [])}
        missing = sorted(set(s.tts_voices) - served)
        return (PASS, f"{len(served)} voices served") if r.status_code == 200 and not missing else (
            FAIL, f"status {r.status_code}; missing curated voices: {', '.join(missing[:5])}")

    async def llm() -> tuple[str, str]:
        if not s.cbg_ai_enabled:
            return SKIP, "AI disabled"
        if isinstance(ctx.llm, CassetteUpstream):
            return SKIP, "cassette upstream (tests only)"
        headers = {"Authorization": f"Bearer {s.cbg_llm_api_key}"} if s.cbg_llm_api_key else {}
        r = await client.get(s.cbg_llm_base_url.rstrip("/") + "/models", headers=headers)
        return (PASS, f"{s.cbg_llm_provider} reachable") if r.status_code == 200 else (FAIL, f"status {r.status_code}")

    async def images() -> tuple[str, str]:
        if not s.cbg_images_enabled:
            return SKIP, "disabled: image generation is not part of Branch (CBG_IMAGES_ENABLED=false)"
        if isinstance(ctx.images, FakeImages):
            return SKIP, "fake images (tests only)"
        if not s.cbg_image_zdr_attested:
            return FAIL, "CBG_IMAGE_ZDR_ATTESTED is not true"
        return PASS, f"{s.cbg_image_provider} configured, ZDR attested (live call: `smoke --image`)"

    async def stripe() -> tuple[str, str]:
        if not s.cbg_billing_enabled:
            return SKIP, "billing disabled"
        if not s.cbg_stripe_webhook_secret:
            return FAIL, "webhook secret missing"
        if isinstance(ctx.billing, FakeStripe):
            return SKIP, "fake Stripe (tests only)"
        try:
            acct = await ctx.billing.account()
        except BillingUnavailable as exc:
            return FAIL, str(exc)
        mode = "live" if s.cbg_stripe_secret_key.startswith(("sk_live_", "rk_live_")) else "test"
        return (PASS, f"account reachable ({mode} mode), {len(s.billing_plans)} plans") if acct.get("id") else (
            FAIL, "no account")

    async def smtp() -> tuple[str, str]:
        if s.cbg_mailer != "smtp":
            return SKIP, f"mailer={s.cbg_mailer}"

        def probe() -> int:
            with smtplib.SMTP(s.cbg_smtp_host, s.cbg_smtp_port, timeout=10) as m:
                code, _ = m.ehlo()
                if s.cbg_smtp_starttls:
                    m.starttls()
                return code

        code = await asyncio.to_thread(probe)
        return (PASS, f"{s.cbg_smtp_host} answers") if 200 <= code < 300 else (FAIL, f"EHLO {code}")

    for name, fn in (("database", database), ("blob store", blobs), ("embeddings", embedder), ("speech (tts)", tts),
                     ("chat upstream", llm), ("images", images), ("stripe", stripe), ("smtp", smtp)):
        await check(name, fn)
    if http is None:
        await client.aclose()
    return out


def render(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = [f"{c.name.ljust(width)}  {c.result}  {c.detail}" for c in checks]
    failed = sum(c.result == FAIL for c in checks)
    lines.append(f"\n{len(checks)} checks, {failed} failed")
    return "\n".join(lines)
