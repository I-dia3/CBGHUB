"""AI gateway routes (Phase 03, spec §2).

Auth is Phase 02's sync principal: desktop device sync token (``Bearer``; the
"API key" Branch's provider path already sends) or the web cookie session with
CSRF/Origin. Gate order: unauthenticated → 401; kill switch (global or per
app) → 503 ``ai_unavailable``; then Phase 01 entitlement with its precedence
``locked_out > frozen > device_revoked > paused`` → 403. Generation and
retrieval need *entitled*; index status follows the read-only rule (paused OK).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import describe, service
from app.api.ai_schemas import (
    AssistIn,
    AssistOut,
    ChatIn,
    ChatOut,
    ConsultIn,
    ConsultOut,
    DescribeImageIn,
    DescribeImageOut,
    IndexStatusOut,
    ModelListOut,
    ModelOut,
    RetrieveIn,
    RetrieveOut,
)
from app.api.deps import get_ctx, get_session
from app.api.v1.sync_deps import SyncPrincipal, _deny, sync_principal
from app.context import AppContext
from app.db.models import AppRegistry

router = APIRouter(tags=["ai"])
P = "/api/v1/ai"


async def ai_principal(
    p: SyncPrincipal = Depends(sync_principal),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> SyncPrincipal:
    if not ctx.settings.cbg_ai_enabled:
        raise service.unavailable()
    app = await session.get(AppRegistry, p.pusher.device.app_id if p.pusher.device else "branch")
    if app is not None and not app.ai_enabled:
        raise service.unavailable()
    return p


async def ai_generate(p: SyncPrincipal = Depends(ai_principal)) -> SyncPrincipal:
    if not p.entitlement.entitled:  # paused accounts: no new generations
        raise _deny(p.entitlement)
    return p


async def ai_read(p: SyncPrincipal = Depends(ai_principal)) -> SyncPrincipal:
    if not p.entitlement.entitled and p.entitlement.code != "paused":
        raise _deny(p.entitlement)
    return p


def _rid(request: Request) -> str:
    return getattr(request.state, "request_id", "") or uuid.uuid4().hex


@router.post(f"{P}/assist", response_model=AssistOut)
async def assist(
    body: AssistIn,
    request: Request,
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Phase 10 features with server RAG: guard-validated Proposals, Ideas and questions, plus their sources."""
    return await service.assist(ctx, session, p.pusher.user.id, body, _rid(request))


@router.post(f"{P}/chat", response_model=ChatOut)
async def chat(
    body: ChatIn,
    request: Request,
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Ask as a tool-calling chat (OpenAI ``tools`` + ``tool_calls``): one round per call. Only Branch's pinned tools
    are forwarded (none deletes, none writes Editorial answers; the prose edit only with an attached passage); Branch
    runs them and sends the results back, at most five rounds per writer turn."""
    return await service.chat(ctx, session, p.pusher.user.id, body, _rid(request))


@router.post(f"{P}/consult", response_model=ConsultOut)
async def consult(
    body: ConsultIn,
    request: Request,
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Phase 11 model review across every book: Finding drafts (check/gap) with verbatim quotes only."""
    return await service.consult(ctx, session, p.pusher.user.id, body, _rid(request))


@router.post(f"{P}/describe-image", response_model=DescribeImageOut)
async def describe_image(
    body: DescribeImageIn,
    request: Request,
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
) -> JSONResponse:
    """Branch Gallery (schema 13): a plain description of one image the writer asks about. The image is
    cleaned (a metadata-free PNG), sent once to cbg-fast and never stored or logged."""
    out = await describe.describe_image(ctx, p.pusher.user.id, body, _rid(request))
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post(f"{P}/retrieve", response_model=RetrieveOut)
async def retrieve(
    body: RetrieveIn,
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Semantic search over the caller's project: verbatim passages and record ids (no LLM)."""
    return await service.retrieve_sources(ctx, session, p.pusher.user.id, body)


@router.get(f"{P}/index-status", response_model=IndexStatusOut)
async def index_status(
    project_id: uuid.UUID = Query(...),
    p: SyncPrincipal = Depends(ai_read),
    ctx: AppContext = Depends(get_ctx),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Index state and counts. Never contents."""
    return await service.index_status(ctx, session, p.pusher.user.id, project_id)


@router.get(f"{P}/openai/v1/models", response_model=ModelListOut, tags=["ai-openai"])
async def models(p: SyncPrincipal = Depends(ai_read), ctx: AppContext = Depends(get_ctx)) -> ModelListOut:
    """Model aliases only; upstream names are never exposed."""
    return ModelListOut(data=[ModelOut(id=a) for a in sorted(ctx.settings.llm_models)])


@router.post(f"{P}/openai/v1/chat/completions", tags=["ai-openai"], response_model=None)
async def chat_completions(
    body: Any = Body(..., description="OpenAI chat-completions request bound to a Branch contract schema"),
    p: SyncPrincipal = Depends(ai_generate),
    ctx: AppContext = Depends(get_ctx),
) -> JSONResponse | StreamingResponse:
    """OpenAI-compatible drop-in for Branch's structured-output calls (D3-6): the
    ``response_format`` must be one of Branch's contract schemas. Streaming is
    buffered until the guard has run."""
    completion, dropped, content = await service.openai_chat(ctx, p.pusher.user.id, body)
    headers = {"x-cbg-dropped": dropped.header(), "Cache-Control": "no-store"}
    if isinstance(body, dict) and body.get("stream") is True:
        chunks = service.sse_chunks(completion, content)

        async def gen():  # noqa: ANN202
            for c in chunks:
                yield c

        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)
    return JSONResponse(completion, headers=headers)
