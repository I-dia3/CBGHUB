"""Visual Studio (Phase 04 §4): OpenAI-compatible image generation and canon-aware
entity images through a zero-data-retention FLUX upstream (D4-9).

Nothing is stored: the image is re-encoded to a clean PNG (no metadata, EXIF or
text chunks survive), returned once and forgotten. Canon is never changed —
Branch shows the result as a Visual Proposal and keeps it only if accepted.
Prompts are never logged.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from PIL import Image

from app.ai import fairuse, promptcraft, service
from app.ai.canon import load_canon
from app.ai.upstream import UpstreamUnavailable
from app.config import Settings
from app.context import AppContext
from app.errors import ApiError

log = logging.getLogger("cbg.ai.images")

SIZES = {"1024x1024": (1024, 1024, "1:1"), "1536x1024": (1536, 1024, "3:2"), "1024x1536": (1024, 1536, "2:3")}
MAX_PROMPT = 2000
MAX_UPSTREAM_BYTES = 20 * 1024 * 1024
MAX_SIDE = 4096
Image.MAX_IMAGE_PIXELS = MAX_SIDE * MAX_SIDE
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
REFUSED = "This image couldn't be made. Try describing it differently."


class ImageRefused(Exception):
    """The provider's safety checker declined, or returned nothing usable."""


class ImageUpstream(Protocol):
    async def generate(self, model: str, prompt: str, width: int, height: int, aspect: str, seed: int) -> bytes: ...


def _refusal(r: httpx.Response) -> bool:
    text = r.text.lower()[:2000] if r.content else ""
    return r.status_code in (400, 422) and any(w in text for w in ("nsfw", "safety", "content", "filter", "policy"))


class _Http:
    def __init__(self, s: Settings, transport: httpx.AsyncBaseTransport | None) -> None:
        self.s = s
        self.base = s.cbg_image_base_url.rstrip("/")
        self.client = httpx.AsyncClient(
            transport=transport, headers={"Authorization": f"Bearer {s.cbg_image_api_key}"},
            timeout=httpx.Timeout(s.cbg_image_timeout_seconds, connect=5.0),
        )

    async def post(self, url: str, **kw: Any) -> httpx.Response:
        last = "error"
        for attempt in range(2):  # one retry on 429/5xx
            try:
                r = await self.client.post(url, **kw)
            except httpx.HTTPError as exc:
                last = type(exc).__name__
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"status {r.status_code}"
                continue
            if _refusal(r):
                raise ImageRefused
            if r.status_code != 200:
                raise UpstreamUnavailable(f"image status {r.status_code}")
            if len(r.content) > MAX_UPSTREAM_BYTES:
                raise UpstreamUnavailable("image too large")
            return r
        raise UpstreamUnavailable(last)


class FireworksImages(_Http):
    """Fireworks FLUX text-to-image (ZDR by default for open models)."""

    async def generate(self, model: str, prompt: str, width: int, height: int, aspect: str, seed: int) -> bytes:
        r = await self.post(f"{self.base}/workflows/{model}/text_to_image",
                            json={"prompt": prompt, "aspect_ratio": aspect, "seed": seed},
                            headers={"Accept": "image/png"})
        if "filter" in (r.headers.get("finish-reason", "") + r.headers.get("x-finish-reason", "")).lower():
            raise ImageRefused
        if r.headers.get("content-type", "").startswith("image/"):
            return r.content
        data = r.json()
        b64 = data.get("base64") or data.get("image") or ""
        if isinstance(b64, list):
            b64 = b64[0] if b64 else ""
        if not b64:
            raise ImageRefused
        return base64.b64decode(b64)


class TogetherImages(_Http):
    """Together FLUX via /images/generations with base64 output (organisation ZDR must be on)."""

    async def generate(self, model: str, prompt: str, width: int, height: int, aspect: str, seed: int) -> bytes:
        r = await self.post(f"{self.base}/images/generations", json={
            "model": model, "prompt": prompt, "width": width, "height": height, "n": 1, "seed": seed,
            "response_format": "base64"})
        item = (r.json().get("data") or [{}])[0]
        if not item.get("b64_json"):
            raise ImageRefused
        return base64.b64decode(item["b64_json"])


class OpenAIImages(_Http):
    """Any OpenAI-style /images/generations (e.g. a self-hosted server later)."""

    async def generate(self, model: str, prompt: str, width: int, height: int, aspect: str, seed: int) -> bytes:
        r = await self.post(f"{self.base}/images/generations", json={
            "model": model, "prompt": prompt, "n": 1, "size": f"{width}x{height}", "response_format": "b64_json"})
        item = (r.json().get("data") or [{}])[0]
        if not item.get("b64_json"):
            raise ImageRefused
        return base64.b64decode(item["b64_json"])


@dataclass
class FakeImages:
    """Deterministic offline images: a JPEG (with EXIF) coloured by the prompt hash, so the PNG
    re-encode and metadata strip are exercised. "REFUSE-ME" in a prompt → refusal."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    fail: bool = False

    async def generate(self, model: str, prompt: str, width: int, height: int, aspect: str, seed: int) -> bytes:
        if self.fail:
            raise UpstreamUnavailable("fake images down")
        self.calls.append({"model": model, "width": width, "height": height, "seed": seed,
                           "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()})
        if "REFUSE-ME" in prompt:
            raise ImageRefused
        h = hashlib.sha256(prompt.encode()).digest()
        img = Image.new("RGB", (width // 16, height // 16), (h[0], h[1], h[2]))
        exif = Image.Exif()
        exif[0x010E] = "provider metadata that must not survive"  # ImageDescription
        buf = io.BytesIO()
        img.save(buf, "JPEG", exif=exif)
        return buf.getvalue()


def make_images(settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> ImageUpstream:
    return {
        "fake": lambda: FakeImages(),
        "fireworks": lambda: FireworksImages(settings, transport),
        "together": lambda: TogetherImages(settings, transport),
        "openai": lambda: OpenAIImages(settings, transport),
    }[settings.cbg_image_provider]()


# ------------------------------------------------------------------- output ---


def clean_png(raw: bytes) -> tuple[bytes, int, int]:
    """Decode, verify and re-encode as a PNG with no metadata. Raises ImageRefused if unusable."""
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in ("PNG", "JPEG", "WEBP") or max(img.size) > MAX_SIDE:
                raise ImageRefused
            clean = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB")
            out = io.BytesIO()
            clean.save(out, "PNG")  # no pnginfo/exif passed: nothing from the provider survives
            return out.getvalue(), clean.width, clean.height
    except (OSError, ValueError, Image.DecompressionBombError):
        raise ImageRefused from None


# --------------------------------------------------------------- operations ---


def _gate(ctx: AppContext) -> None:
    if not ctx.settings.cbg_images_enabled:
        raise service.unavailable()


async def _generate(ctx: AppContext, user_id: uuid.UUID, alias: str, prompt: str, size: str) -> tuple[bytes, int, int, int]:
    width, height, aspect = SIZES[size]
    model = ctx.settings.image_models[alias]
    await fairuse.admit_units(ctx, user_id, "image", 1)
    seed = random.SystemRandom().randrange(1, 2**31)
    started = time.monotonic()
    try:
        raw = await ctx.images.generate(model, prompt, width, height, aspect, seed)
        png, w, h = clean_png(raw)
    except ImageRefused:
        await fairuse.record_usage(ctx, user_id, "images", dropped=1)
        raise ApiError(422, "image_refused", REFUSED) from None
    except UpstreamUnavailable:
        await fairuse.record_usage(ctx, user_id, "images", errors=1)
        raise service.unavailable() from None
    await fairuse.record_usage(ctx, user_id, "images", images=1)
    log.info("image generated", extra={"cbg": {"user_id": str(user_id), "model": alias, "bytes": len(png),
                                               "latency_ms": int(1000 * (time.monotonic() - started))}})
    return png, w, h, seed


def _clean_prompt(prompt: Any) -> str:
    if not isinstance(prompt, str):
        raise service.unsupported("prompt is required.")
    p = _CONTROL.sub(" ", prompt).strip()
    if not p or len(p) > MAX_PROMPT:
        raise service.unsupported(f"prompt must be 1–{MAX_PROMPT} characters.")
    return p


async def generations(ctx: AppContext, user_id: uuid.UUID, body: Any) -> dict[str, Any]:
    """OpenAI shape; always one base64 PNG, never a URL (D4-10)."""
    _gate(ctx)
    if not isinstance(body, dict):
        raise service.unsupported("The request must be a JSON object.")
    alias = body.get("model", "cbg-image")
    if alias not in ctx.settings.image_models:
        raise service.unsupported("Use the cbg-image or cbg-image-fast model.")
    if body.get("n", 1) != 1:
        raise service.unsupported("n must be 1.")
    size = body.get("size", "1024x1024")
    if size not in SIZES:
        raise service.unsupported("size must be 1024x1024, 1536x1024 or 1024x1536.")
    if body.get("response_format", "b64_json") != "b64_json":
        raise service.unsupported("Only b64_json output is offered.")
    png, *_ = await _generate(ctx, user_id, alias, _clean_prompt(body.get("prompt")), size)
    return {"created": int(ctx.clock.now().timestamp()), "data": [{"b64_json": base64.b64encode(png).decode()}]}


async def entity(ctx: AppContext, session: Any, user_id: uuid.UUID, body: Any) -> dict[str, Any]:
    """Craft the prompt from the canon at head (Branch promptCraft rules), then generate."""
    _gate(ctx)
    p = await service._project(session, user_id, body.project_id)
    canon = await load_canon(ctx, session, p)
    await session.rollback()
    slot = "map" if body.slot == "map" else body.entity_type
    rec = canon.record(body.entity_type, body.entity_id)
    if rec is None or slot not in promptcraft.SLOTS:
        raise ApiError(404, "not_found", "Record not found.")
    style = body.style if body.style in promptcraft.STYLES else promptcraft.default_style(
        slot, (canon.profile or {}).get("notes", {}).get("visual_style") if canon.profile else None)
    if body.writer_prompt:
        prompt = _clean_prompt(body.writer_prompt)
    else:
        prompt = _clean_prompt(_draft(canon, rec, slot, style, body))
    size = "1024x1024" if promptcraft.aspect_of(slot) == "square" else "1536x1024"
    png, w, h, seed = await _generate(ctx, user_id, body.model, prompt, size)
    return {"image_b64": base64.b64encode(png).decode(), "mime_type": "image/png", "width": w, "height": h,
            "byte_size": len(png), "prompt": prompt, "style": style, "seed": seed, "generator": "provider",
            "slot": "map" if slot == "map" else "image"}


def _draft(canon: Any, rec: Any, slot: str, style: str, body: Any) -> str:
    """Branch VisualProposalPreview `draft()`: world for setting/mood, places for maps, profile visual style."""
    data = rec.data
    if slot == "map":
        world: dict[str, Any] = data
    elif rec.entity_type == "location":
        w = canon.record("world", str(data.get("world_id")))
        world = w.data if w else {}
    else:
        story = canon.record("story", rec.story_id or "") or next(
            (r for (et, _), r in canon.records.items() if et == "story"), None)
        ids = (story.data.get("world_ids") if story else None) or []
        w = canon.record("world", ids[0]) if ids else None
        world = w.data if w else {}
    places = None
    if slot == "map":
        places = [r.name for (et, _), r in canon.records.items()
                  if et == "location" and r.data.get("world_id") == rec.key]
    setting = world["time_period"] if world.get("time_period") is not None else data.get("atmosphere")
    if body.setting:
        setting = body.setting
    mood = world["core_themes"] if world.get("core_themes") is not None else None
    if mood is None:
        story = canon.record("story", rec.story_id or "")
        themes = story.data.get("themes") if story else None
        mood = ", ".join(themes) if isinstance(themes, list) else None
    if body.mood:
        mood = body.mood
    visual = ((canon.profile or {}).get("notes") or {}).get("visual_style")
    return promptcraft.craft_prompt(
        slot, data, rec.name, style,
        setting=setting if isinstance(setting, str) else None,
        mood=mood if isinstance(mood, str) else None,
        visual_style=visual if isinstance(visual, str) else None,
        places=places,
    )
