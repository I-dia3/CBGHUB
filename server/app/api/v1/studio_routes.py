"""Phase 04 studio routes: background reviews (audits, results inbox), speech and images.

Same gate as Phase 03 (401 → 503 kill switch → 403 entitlement). Speech and
images are generations (entitled only, D4-8); pulling results made before a
pause and listing jobs follow the read-only rule. Speech and image endpoints are
also served under the OpenAI-compatible base, so one Branch provider entry
covers text, images and speech (D4-15).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import audits, images, service, speech
from app.api.ai_schemas import (
    AckIn,
    AckOut,
    AuditIn,
    AuditJobOut,
    AuditJobsOut,
    EntityImageIn,
    EntityImageOut,
    ResultsOut,
    ScriptIn,
    ScriptOut,
    VoicesOut,
)
from app.api.deps import get_ctx, get_session
from app.api.v1.ai_routes import ai_generate, ai_read
from app.api.v1.sync_deps import SyncPrincipal
from app.context import AppContext

router = APIRouter(tags=["ai-studio"])
OPENAI = "/api/v1/ai/openai/v1"


def _speech_on(ctx: AppContext) -> None:
    if not ctx.settings.cbg_tts_enabled:
        raise service.unavailable()


# ------------------------------------------------------- background reviews ---


@router.post("/api/v1/ai/audits", response_model=AuditJobOut, status_code=202)
async def request_audit(
    body: AuditIn,
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AuditJobOut:
    """Queue a background review of a scene set, chapter, story or the whole project."""
    job = await audits.request_review(ctx, session, p.pusher.user.id, body)
    return AuditJobOut.model_validate(job, from_attributes=True)


@router.get("/api/v1/ai/audits", response_model=AuditJobsOut)
async def list_audits(
    project_id: uuid.UUID = Query(...),
    p: SyncPrincipal = Depends(ai_read),
    session: AsyncSession = Depends(get_session),
) -> AuditJobsOut:
    """Recent background reviews: state and counts only."""
    jobs = await audits.jobs(session, p.pusher.user.id, project_id)
    return AuditJobsOut(items=[AuditJobOut.model_validate(j, from_attributes=True) for j in jobs])


@router.get("/api/v1/ai/results", response_model=ResultsOut)
async def results(
    project_id: uuid.UUID = Query(...),
    after: uuid.UUID | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    p: SyncPrincipal = Depends(ai_read),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Pending background Proposals and Findings, re-validated against the head on every pull."""
    return await audits.pull(ctx, session, p.pusher.user.id, project_id, after, limit)


@router.post("/api/v1/ai/results/ack", response_model=AckOut)
async def ack(
    body: AckIn,
    p: SyncPrincipal = Depends(ai_read),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> AckOut:
    """Record what the writer did (status only; the decision itself lives in Branch's memory)."""
    return AckOut(updated=await audits.ack(ctx, session, p.pusher.user.id, body.ids, body.outcome))


# ------------------------------------------------------------------ speech ---


async def _speech(body: Any, p: SyncPrincipal, ctx: AppContext, session: AsyncSession) -> Response:
    _speech_on(ctx)
    out = await speech.speak(ctx, session, p.pusher.user.id, body)
    return Response(out.audio, media_type=out.media_type,
                    headers={"x-cbg-cache": "hit" if out.cached else "miss", "Cache-Control": "no-store"})


@router.post("/api/v1/audio/speech", response_class=Response,
             responses={200: {"content": {"audio/mpeg": {}}, "description": "Audio"}})
async def audio_speech(
    body: Any = Body(..., description="OpenAI audio/speech request (model cbg-voice)"),
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Self-hosted Kokoro speech, cached per user per sentence (sealed)."""
    return await _speech(body, p, ctx, session)


@router.post(f"{OPENAI}/audio/speech", response_class=Response, tags=["ai-openai"],
             responses={200: {"content": {"audio/mpeg": {}}, "description": "Audio"}})
async def openai_audio_speech(
    body: Any = Body(...),
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Alias of /api/v1/audio/speech under the OpenAI-compatible base."""
    return await _speech(body, p, ctx, session)


@router.get("/api/v1/audio/voices", response_model=VoicesOut)
async def audio_voices(p: SyncPrincipal = Depends(ai_generate), ctx: AppContext = Depends(get_ctx)) -> VoicesOut:
    """Curated Kokoro voices."""
    _speech_on(ctx)
    return VoicesOut(voices=speech.voices(ctx.settings))  # type: ignore[arg-type]


@router.get("/api/v1/audio/voices/{voice_id}/preview", response_class=Response,
            responses={200: {"content": {"audio/mpeg": {}}, "description": "Audio"}})
async def audio_preview(
    voice_id: str, p: SyncPrincipal = Depends(ai_generate), ctx: AppContext = Depends(get_ctx),
) -> Response:
    """A fixed sample sentence in this voice, for auditioning."""
    _speech_on(ctx)
    return Response(await speech.preview(ctx, p.pusher.user.id, voice_id), media_type="audio/mpeg",
                    headers={"Cache-Control": "no-store"})


@router.post("/api/v1/audio/script", response_model=ScriptOut)
async def audio_script(
    body: ScriptIn,
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """A scene as narration and dialogue segments (UTF-16 offsets) with a voice each. Offsets and voice ids only."""
    _speech_on(ctx)
    return await speech.script(ctx, session, p.pusher.user.id, body)


# ------------------------------------------------------------------ images ---


async def _images(body: Any, p: SyncPrincipal, ctx: AppContext) -> dict[str, Any]:
    return await images.generations(ctx, p.pusher.user.id, body)


@router.post("/api/v1/images/generations")
async def images_generations(
    body: Any = Body(..., description="OpenAI images/generations request (cbg-image, b64_json only)"),
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    """One PNG (metadata stripped) as b64_json. Nothing is stored."""
    return await _images(body, p, ctx)


@router.post(f"{OPENAI}/images/generations", tags=["ai-openai"])
async def openai_images_generations(
    body: Any = Body(...), p: SyncPrincipal = Depends(ai_generate), ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    """Alias of /api/v1/images/generations under the OpenAI-compatible base."""
    return await _images(body, p, ctx)


@router.post("/api/v1/images/entity", response_model=EntityImageOut)
async def images_entity(
    body: EntityImageIn,
    request: Request,
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """A Visual Proposal for a record, prompted from its canon with Branch's promptCraft rules."""
    return await images.entity(ctx, session, p.pusher.user.id, body)
