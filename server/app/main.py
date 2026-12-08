"""App factory: ``uvicorn app.main:create_app --factory``."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.ai.embedder import make_embedder
from app.ai.images import make_images
from app.ai.speech import make_tts
from app.ai.upstream import make_llm
from app.api.admin.routes import router as admin_router
from app.api.v1.ai_routes import router as ai_router
from app.api.v1.hub_routes import router as hub_router
from app.api.v1.routes import router as customer_router
from app.api.v1.studio_routes import router as studio_router
from app.api.v1.sync_routes import router as sync_router
from app.clock import Clock, FrozenClock, SystemClock
from app.config import Settings
from app.context import AppContext
from app.db.session import make_engine, make_sessionmaker
from app.errors import install_handlers
from app.logging import configure_logging, request_id_var
from app.security.keywrap import LocalKeyWrapper
from app.security.passwords import PasswordService
from app.services.mailer import Mailer, make_mailer
from app.services.stripe_client import make_stripe
from app.services.vault import make_blob_store

log = logging.getLogger("cbg.api")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Request ids, realm/host separation, no-store on sensitive responses."""

    def __init__(self, app, settings: Settings) -> None:  # noqa: ANN001
        super().__init__(app)
        self.s = settings

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        incoming = request.headers.get("x-request-id", "")
        request.state.request_id = incoming if _REQUEST_ID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(request.state.request_id)
        try:
            return await self._dispatch(request, call_next)
        finally:
            request_id_var.reset(token)

    async def _dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        admin_host = self.s.cbg_admin_host
        if admin_host:
            host = (request.headers.get("host") or "").split(":")[0].lower()
            is_admin_host = host == admin_host.lower()
            # /admin/v1/* only on the admin host; /api/v1/* never on it.
            if (path.startswith("/admin/") and not is_admin_host) or (path.startswith("/api/") and is_admin_host):
                return JSONResponse({"code": "not_found", "message": "Not found."}, status_code=404)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        if path.startswith(("/admin/", "/api/v1/auth", "/api/v1/me", "/api/v1/device", "/api/v1/sync", "/api/v1/provenance/sign", "/api/v1/ai", "/api/v1/audio", "/api/v1/images", "/api/v1/billing")):
            response.headers["Cache-Control"] = "no-store"
        if path.startswith("/admin/"):
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response


def build_context(
    settings: Settings, clock: Clock | None = None, mailer: Mailer | None = None, blob_store: Any = None,
    llm: Any = None, embedder: Any = None, tts: Any = None, images: Any = None, billing: Any = None,
) -> AppContext:
    if clock is None:
        clock = (
            FrozenClock(datetime.fromisoformat(settings.cbg_test_clock_start))
            if settings.cbg_env == "test"
            else SystemClock()
        )
    engine = make_engine(settings.database_url)
    return AppContext(
        settings=settings,
        clock=clock,
        engine=engine,
        sessionmaker=make_sessionmaker(engine),
        mailer=mailer or make_mailer(settings),
        passwords=PasswordService(
            time_cost=settings.cbg_argon2_time_cost,
            memory_kib=settings.cbg_argon2_memory_kib,
            parallelism=settings.cbg_argon2_parallelism,
        ),
        key_wrapper=LocalKeyWrapper(settings.cbg_kek_id, settings.kek_bytes, settings.retired_keks),
        license_seed=settings.license_signing_seed,
        blob_store=blob_store or make_blob_store(settings),
        llm=llm or make_llm(settings),
        embedder=embedder or make_embedder(settings),
        tts=tts or make_tts(settings),
        images=images or make_images(settings),
        billing=billing or make_stripe(settings),
    )


def create_app(settings: Settings | None = None, *, ctx: AppContext | None = None) -> FastAPI:
    settings = settings or (ctx.settings if ctx else Settings())
    configure_logging()
    context = ctx or build_context(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await context.engine.dispose()

    app = FastAPI(
        title="CBG Hub API",
        version="1.0.0",
        description="CreateBeGreat platform: identity, licensing, Creator Stamps, staff admin.",
        lifespan=lifespan,
        docs_url="/docs" if settings.cbg_env != "prod" else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.cbg_env != "prod" else None,
    )
    app.state.ctx = context
    install_handlers(app)
    app.include_router(customer_router)
    app.include_router(sync_router)
    app.include_router(ai_router)
    app.include_router(studio_router)
    app.include_router(hub_router)
    app.include_router(admin_router)
    if settings.test_hooks_enabled:
        from app.api.test_hooks import router as test_router

        app.include_router(test_router)
    app.add_middleware(RequestContextMiddleware, settings=settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,  # exact-origin allow-list, never "*"
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["Content-Type", "X-CBG-CSRF", "X-Request-ID", "If-Match", "X-CBG-Expect-User"],
        expose_headers=["X-Request-ID", "x-cbg-dropped"],
        max_age=600,
    )
    return app
