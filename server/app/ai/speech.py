"""Multi-voice read-aloud (Phase 04 §3): self-hosted Kokoro-82M behind an
OpenAI-compatible ``/audio/speech``, a sealed per-user sentence cache, and the
narration/dialogue script for per-character voices.

Prose sent for speech is never logged or stored in clear: cached audio is
sealed with the user's vault key and found by a keyed HMAC of the sentence.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Protocol

import branch_core
import httpx
from cryptography.exceptions import InvalidTag
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import fairuse, sealed, service
from app.ai.canon import Canon, load_canon
from app.ai.rls import as_user
from app.ai.upstream import UpstreamUnavailable
from app.config import Settings
from app.context import AppContext
from app.db.models import AudioCache
from app.errors import ApiError
from app.services import sync, vault

log = logging.getLogger("cbg.ai.speech")

FORMATS = {"mp3": "audio/mpeg", "opus": "audio/ogg", "wav": "audio/wav", "flac": "audio/flac"}
MODELS = {"cbg-voice", "tts-1", "tts-1-hd"}  # OpenAI names accepted so unconfigured clients still work
OPENAI_VOICES = {"alloy": "af_alloy", "echo": "am_echo", "fable": "bm_fable", "onyx": "am_onyx", "nova": "af_nova",
                 "shimmer": "af_heart", "ash": "am_adam", "coral": "af_bella", "sage": "bf_emma"}
PREVIEW_TEXT = "The bridge held through the storm, and the river carried our voices into the dark."
MAX_INPUT = 4096


class TtsUpstream(Protocol):
    async def speech(self, voice: str, text: str, fmt: str, speed: float) -> bytes: ...


class HttpTts:
    """Kokoro-FastAPI (OpenAI-compatible) on the internal network."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.s = settings
        self._url = settings.cbg_tts_base_url.rstrip("/") + "/audio/speech"
        self._client = httpx.AsyncClient(transport=transport,
                                         timeout=httpx.Timeout(settings.cbg_tts_timeout_seconds, connect=5.0))

    async def speech(self, voice: str, text: str, fmt: str, speed: float) -> bytes:
        body = {"model": self.s.cbg_tts_model, "input": text, "voice": voice, "response_format": fmt, "speed": speed}
        try:
            r = await self._client.post(self._url, json=body)
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(type(exc).__name__) from None
        if r.status_code != 200 or not r.content:
            raise UpstreamUnavailable(f"tts status {r.status_code}")
        return r.content


@dataclass
class FakeTts:
    """Deterministic offline speech: bytes derived from sha256(voice ‖ speed ‖ format ‖ text),
    length proportional to the text. ``calls`` counts synthesis requests."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    fail: bool = False

    async def speech(self, voice: str, text: str, fmt: str, speed: float) -> bytes:
        if self.fail:
            raise UpstreamUnavailable("fake tts down")
        self.calls.append({"voice": voice, "chars": len(text), "fmt": fmt, "speed": speed})
        digest = hashlib.sha256(f"{voice}|{speed}|{fmt}|{text}".encode()).digest()
        if fmt == "wav":  # a valid 24 kHz mono 16-bit WAV, ~60 ms of "audio" per character
            pcm = (digest * (len(text) * 90 // 32 + 1))[: len(text) * 2880]
            fmt_chunk = b"fmt " + (16).to_bytes(4, "little") + (1).to_bytes(2, "little") + (1).to_bytes(2, "little") \
                + (24000).to_bytes(4, "little") + (48000).to_bytes(4, "little") + (2).to_bytes(2, "little") \
                + (16).to_bytes(2, "little")
            body = b"WAVE" + fmt_chunk + b"data" + len(pcm).to_bytes(4, "little") + pcm
            return b"RIFF" + len(body).to_bytes(4, "little") + body
        head = {"mp3": b"ID3\x04\x00", "opus": b"OggS", "flac": b"fLaC"}[fmt]
        return head + digest * max(1, len(text) // 8)


def make_tts(settings: Settings) -> TtsUpstream:
    return FakeTts() if settings.cbg_tts_provider == "fake" else HttpTts(settings)


# ------------------------------------------------------------------- voices ---


def resolve_voice(settings: Settings, voice: str | None) -> str | None:
    """A curated Kokoro id, a 2-part blend of curated ids, or an OpenAI name → id. None if invalid."""
    if not voice:
        return settings.cbg_tts_narrator_voice
    voice = OPENAI_VOICES.get(voice, voice)
    parts = voice.split("+")
    if 1 <= len(parts) <= 2 and all(p in settings.tts_voices for p in parts):
        return voice
    return None


def voices(settings: Settings) -> list[dict[str, str]]:
    return list(settings.tts_voices.values())


# -------------------------------------------------------------- concurrency ---

_GATES: dict[int, asyncio.Semaphore] = {}


def _gate(ctx: AppContext) -> asyncio.Semaphore:
    sem = _GATES.get(id(ctx))
    if sem is None:
        sem = _GATES[id(ctx)] = asyncio.Semaphore(max(1, ctx.settings.cbg_tts_concurrency))
    return sem


async def _synth(ctx: AppContext, voice: str, text: str, fmt: str, speed: float) -> bytes:
    gate = _gate(ctx)
    try:
        await asyncio.wait_for(gate.acquire(), timeout=ctx.settings.cbg_tts_queue_wait_seconds)
    except TimeoutError:
        raise service.unavailable() from None
    try:
        return await ctx.tts.speech(voice, text, fmt, speed)
    except UpstreamUnavailable:
        raise service.unavailable() from None
    finally:
        gate.release()


# -------------------------------------------------------------------- cache ---


def cache_key(dek: bytes, settings: Settings, voice: str, speed: float, fmt: str, text: str) -> bytes:
    msg = json.dumps([settings.cbg_tts_engine_version, voice, round(speed, 3), fmt, text], ensure_ascii=False)
    return hmac.new(dek, b"cbg-audio-key-v1\0" + msg.encode(), hashlib.sha256).digest()


async def _evict(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID) -> None:
    """60 days since last use, then least-recently-used beyond the per-user cap."""
    s = ctx.settings
    cutoff = ctx.clock.now() - timedelta(days=s.cbg_tts_cache_days)
    old = (await session.scalars(select(AudioCache).where(
        AudioCache.user_id == user_id, AudioCache.last_used_at < cutoff))).all()
    total = int(await session.scalar(select(func.coalesce(func.sum(AudioCache.byte_size), 0)).where(
        AudioCache.user_id == user_id)) or 0)
    doomed = list(old)
    total -= sum(r.byte_size for r in old)
    if total > s.cbg_tts_cache_bytes:
        lru = (await session.scalars(select(AudioCache).where(
            AudioCache.user_id == user_id, AudioCache.last_used_at >= cutoff).order_by(AudioCache.last_used_at))).all()
        for r in lru:
            if total <= s.cbg_tts_cache_bytes:
                break
            doomed.append(r)
            total -= r.byte_size
    for r in doomed:
        await ctx.blob_store.delete(r.object_key)
        await session.execute(delete(AudioCache).where(AudioCache.user_id == user_id,
                                                       AudioCache.cache_key == r.cache_key))


@dataclass(frozen=True, slots=True)
class Speech:
    audio: bytes
    media_type: str
    cached: bool


def _validate(ctx: AppContext, body: Any) -> tuple[str, str, str, float, uuid.UUID | None]:
    if not isinstance(body, dict):
        raise service.unsupported("The request must be a JSON object.")
    if body.get("model", "cbg-voice") not in MODELS:
        raise service.unsupported("Use the cbg-voice model.")
    text = body.get("input")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT:
        raise service.unsupported(f"input must be 1–{MAX_INPUT} characters.")
    voice = resolve_voice(ctx.settings, body.get("voice"))
    if voice is None:
        raise service.unsupported("Unknown voice. GET /api/v1/audio/voices lists them.")
    fmt = body.get("response_format", "mp3")
    if fmt not in FORMATS:
        raise service.unsupported("response_format must be mp3, opus, wav or flac.")
    speed = body.get("speed", 1.0)
    if not isinstance(speed, (int, float)) or isinstance(speed, bool) or not 0.5 <= speed <= 2.0:
        raise service.unsupported("speed must be between 0.5 and 2.0.")
    project = body.get("project_id")
    try:
        pid = uuid.UUID(project) if isinstance(project, str) else None
    except ValueError:
        raise service.unsupported("project_id must be a uuid.") from None
    return text, voice, fmt, float(speed), pid


async def speak(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, body: Any) -> Speech:
    text, voice, fmt, speed, project_id = _validate(ctx, body)
    if project_id is not None:
        await sync.get_project(session, user_id, project_id)  # another user's id → 404
    key_id, dek = await vault.vault_key(ctx, session, user_id)
    key = cache_key(dek, ctx.settings, voice, speed, fmt, text)
    await as_user(session, user_id)
    now = ctx.clock.now()
    row = await session.get(AudioCache, (user_id, key))
    if row is not None:
        try:
            blob = await ctx.blob_store.get(row.object_key)
            audio = sealed.open_sealed(
                sealed.AUDIO, await vault.vault_key_by_id(ctx, session, user_id, sealed.key_id_of(sealed.AUDIO, blob)),
                sealed.audio_aad(user_id, key), blob)
        except (OSError, ValueError, KeyError, InvalidTag):
            await session.execute(delete(AudioCache).where(AudioCache.user_id == user_id, AudioCache.cache_key == key))
            await session.commit()
        else:
            row.last_used_at = now
            await session.commit()
            await fairuse.record_usage(ctx, user_id, "speech", cache_hits=1)
            return Speech(audio, FORMATS[fmt], True)
    await session.commit()  # no transaction is held while synthesising
    await fairuse.admit_units(ctx, user_id, "speech", len(text))
    audio = await _synth(ctx, voice, text, fmt, speed)
    blob = sealed.seal(sealed.AUDIO, dek, key_id, sealed.audio_aad(user_id, key), audio)
    object_key = "audio/" + vault.object_key(dek, user_id, hashlib.sha256(key).digest())
    await ctx.blob_store.put(object_key, blob)
    await as_user(session, user_id)
    existing = await session.get(AudioCache, (user_id, key))
    if existing is None:
        session.add(AudioCache(user_id=user_id, cache_key=key, object_key=object_key, byte_size=len(blob),
                               voice=voice, project_id=project_id, created_at=now, last_used_at=now))
        await session.flush()
        await _evict(ctx, session, user_id)
    await session.commit()
    await fairuse.record_usage(ctx, user_id, "speech", characters=len(text))
    return Speech(audio, FORMATS[fmt], False)


_PREVIEWS: dict[tuple[int, str], bytes] = {}


async def preview(ctx: AppContext, user_id: uuid.UUID, voice_id: str) -> bytes:
    """A fixed sample sentence (no user data), cached in memory for everyone."""
    if voice_id not in ctx.settings.tts_voices:
        raise ApiError(404, "not_found", "Unknown voice.")
    k = (id(ctx), voice_id)
    if k not in _PREVIEWS:
        await fairuse.admit(ctx, user_id, generation=False)
        _PREVIEWS[k] = await _synth(ctx, voice_id, PREVIEW_TEXT, "mp3", 1.0)
    return _PREVIEWS[k]


# ------------------------------------------------------------------- script ---


def _cast_members(canon: Canon) -> list[tuple[str, list[str]]]:
    """(entity id, names) for every character in the project (story and shared canon)."""
    chars = [r for (et, _), r in canon.records.items() if et == "character"]
    firsts: dict[str, int] = {}
    for r in chars:
        first = r.name.split()[0] if r.name.split() else ""
        firsts[first.lower()] = firsts.get(first.lower(), 0) + 1
    out = []
    for r in sorted(chars, key=lambda x: x.key):
        names = [r.name]
        first = r.name.split()[0] if r.name.split() else ""
        if first and first != r.name and len(first) >= 3 and firsts.get(first.lower()) == 1:
            names.append(first)
        out.append((r.key, names))
    return out


def _default_voice(settings: Settings, entity_id: str, taken: set[str]) -> str:
    pool = [v for v in settings.tts_voices if v not in taken] or list(settings.tts_voices)
    return pool[int.from_bytes(hashlib.sha256(entity_id.encode()).digest()[:4], "big") % len(pool)]


async def script(ctx: AppContext, session: AsyncSession, user_id: uuid.UUID, body: Any) -> dict[str, Any]:
    p = await service._project(session, user_id, body.project_id)
    await fairuse.admit(ctx, user_id, generation=False)
    canon = await load_canon(ctx, session, p)
    scene = canon.scenes.get(body.scene_id)
    if scene is None:
        raise ApiError(404, "not_found", "Scene not found.")
    prose = await canon.prose(session, scene.id) or ""
    await session.rollback()
    s = ctx.settings
    cast: dict[str, Any] = body.cast.model_dump() if body.cast else {}
    if not cast:
        synced = canon.voice_casts.get(scene.story_id or "") or next(iter(canon.voice_casts.values()), None)
        if isinstance(synced, dict):
            cast = synced
    narrator = resolve_voice(s, cast.get("narrator")) or s.cbg_tts_narrator_voice
    unattributed = resolve_voice(s, cast.get("unattributed")) or s.cbg_tts_unattributed_voice
    assigned = cast.get("characters") if isinstance(cast.get("characters"), dict) else {}
    members = _cast_members(canon)
    taken = {narrator, unattributed}
    voice_of: dict[str, str] = {}
    for eid, _ in members:
        v = resolve_voice(s, assigned.get(eid)) if isinstance(assigned.get(eid), str) else None
        voice_of[eid] = v or _default_voice(s, eid, taken)
    segments = []
    for kind, start, end, speaker in branch_core.dialogue_script(prose, [names for _, names in members]):
        who = members[speaker][0] if speaker is not None else None
        voice = narrator if kind == "narration" else (voice_of[who] if who else unattributed)
        segments.append({"kind": kind, "start": start, "end": end, "speaker": who, "voice": voice})
    return {"scene_id": scene.id, "revision": canon.revision, "narrator": narrator, "unattributed": unattributed,
            "segments": segments}
