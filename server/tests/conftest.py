"""Test fixtures. Real PostgreSQL 16 (+pgvector), connecting as cbg_app so
privilege guarantees are actually exercised; the owner role is used only for
migrations and between-test cleanup. Injected frozen clock, outbox mailer,
no network.

Run via ``just test-server`` (Docker toolbox) or, with a local branch_core
build and the test DB on 127.0.0.1:55433, plain ``pytest``.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.ai.embedder import FakeEmbedder
from app.ai.images import FakeImages
from app.ai.speech import FakeTts
from app.ai.upstream import CassetteUpstream
from app.clock import FrozenClock
from app.config import Settings
from app.context import AppContext
from app.main import build_context, create_app
from app.services.mailer import OutboxMailer
from app.services.vault import LocalFsBlobStore

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = SERVER_DIR.parent
T0 = datetime(2027, 1, 1, tzinfo=UTC)
CASSETTES = SERVER_DIR / "tests" / "cassettes"

_HOST = os.environ.get("CBG_TEST_DB_HOST", "127.0.0.1")
_PORT = "5432" if _HOST != "127.0.0.1" else "55433"
APP_URL = os.environ.get("DATABASE_URL", f"postgresql+asyncpg://cbg_app:cbg_app_test@{_HOST}:{_PORT}/cbg")
OWNER_URL = os.environ.get(
    "MIGRATION_DATABASE_URL", f"postgresql+asyncpg://cbg_owner:cbg_owner_test@{_HOST}:{_PORT}/cbg"
)

API = "https://api.cbg.localhost"
ADMIN = "https://admin.cbg.localhost"
WEB_ORIGIN = "https://cbg.localhost"
BRANCH_ORIGIN = "https://branch.cbg.localhost"
ADMIN_ORIGIN = ADMIN
WEBHOOK_SECRET = "whsec_test_0123456789abcdef"

TABLES = (
    "billing_events, subscriptions, billing_customers, device_unlinks, "
    "audio_cache, ai_results, ai_jobs, rag_chunks, rag_sources, index_jobs, ai_usage, ai_buckets, "
    "provenance_signatures, blobs, project_records, project_entries, project_revisions, projects, vault_keys, "
    "creator_stamp_keys, staff_sessions, licensed_devices, device_auth_codes, email_tokens, auth_sessions, "
    "oauth_identities, creator_stamps, admin_audit_logs, staff_users, users"
)


def make_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "cbg_env": "test",
        "database_url": APP_URL,
        "migration_database_url": OWNER_URL,
        "cbg_license_signing_key": "11" * 32,
        "cbg_license_key_id": "test-2027-01",
        "cbg_kek": "22" * 32,
        "cbg_kek_id": "kek-test",
        "cbg_jwt_secret_customer": "customer-jwt-secret-for-tests-only-0123456789",
        "cbg_staff_totp_key": "33" * 32,
        "cbg_stamp_authority_key": "44" * 32,
        "cbg_stamp_authority_key_id": "sa-test-1",
        "cbg_jwt_secret_device": "device-jwt-secret-for-tests-only-0123456789",
        "cbg_cookie_domain": ".cbg.localhost",
        "cbg_allowed_origins": f"{WEB_ORIGIN},{BRANCH_ORIGIN}",
        "cbg_admin_origin": ADMIN_ORIGIN,
        "cbg_admin_host": "admin.cbg.localhost",
        "cbg_auth_public_url": f"{WEB_ORIGIN}/auth",
        "cbg_mailer": "outbox",
        "cbg_staff_mfa_required": True,
        # Phase 03: fully offline AI (spec §9)
        "cbg_llm_provider": "cassette",
        "cbg_llm_cassette_dir": str(CASSETTES),
        "cbg_embed_provider": "fake",
        # Phase 04: offline speech and images
        "cbg_tts_provider": "fake",
        "cbg_images_enabled": True,
        "cbg_image_provider": "fake",
        # Phase 05: offline billing (signed test webhooks, stubbed Stripe API)
        "cbg_billing_enabled": True,
        "cbg_billing_provider": "fake",
        "cbg_stripe_webhook_secret": WEBHOOK_SECRET,
        "cbg_hub_public_url": f"{WEB_ORIGIN}/hub",
        "cbg_api_public_url": API,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[arg-type]


def _alembic(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "MIGRATION_DATABASE_URL": OWNER_URL, "PYTHONPATH": str(SERVER_DIR)}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=SERVER_DIR, env=env, capture_output=True, text=True, check=False
    )


@pytest.fixture(scope="session", autouse=True)
def socket_guard():
    """Fail any test that opens a network connection other than to the test
    Postgres (spec §9): every AI suite runs offline."""
    # The test database(s) actually configured (CI uses DATABASE_URL on :5432, the toolbox :5432, local :55433).
    allowed_ports = {make_url(u).port or 5432 for u in (APP_URL, OWNER_URL)}
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def check(sock: socket.socket, address: object) -> None:
        if sock.family == getattr(socket, "AF_UNIX", None):
            return
        if not (isinstance(address, tuple) and len(address) >= 2 and address[1] in allowed_ports):
            raise RuntimeError(f"network access blocked in tests: {address!r}")

    def connect(sock: socket.socket, address: object) -> None:
        check(sock, address)
        return real_connect(sock, address)

    def connect_ex(sock: socket.socket, address: object) -> int:
        check(sock, address)
        return real_connect_ex(sock, address)

    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]
    yield
    socket.socket.connect, socket.socket.connect_ex = real_connect, real_connect_ex  # type: ignore[method-assign]


@pytest.fixture(scope="session")
def alembic():
    return _alembic


@pytest.fixture(scope="session", autouse=True)
def migrated() -> None:
    down = _alembic("downgrade", "base")
    assert down.returncode == 0, down.stderr
    up = _alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr


@pytest.fixture
async def owner_engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(OWNER_URL, pool_size=2)
    yield engine
    await engine.dispose()


async def wipe(owner: AsyncEngine) -> None:
    async with owner.begin() as conn:
        await conn.execute(text("ALTER TABLE admin_audit_logs DISABLE TRIGGER USER"))
        await conn.execute(text("ALTER TABLE provenance_signatures DISABLE TRIGGER USER"))
        await conn.execute(text(f"TRUNCATE {TABLES} CASCADE"))
        await conn.execute(text("ALTER TABLE admin_audit_logs ENABLE TRIGGER USER"))
        await conn.execute(text("ALTER TABLE provenance_signatures ENABLE TRIGGER USER"))
        await conn.execute(text("UPDATE app_registry SET status = 'active', lease_ttl_days = 14, ai_enabled = true"))
        await conn.execute(text("DELETE FROM app_registry WHERE app_id LIKE 'test-%'"))
        await conn.execute(text("UPDATE app_registry SET availability = 'live', sort_order = 1 WHERE app_id = 'branch'"))


@pytest.fixture
async def ctx(owner_engine: AsyncEngine, tmp_path: Path) -> AsyncIterator[AppContext]:
    await wipe(owner_engine)
    settings = make_settings()
    context = build_context(
        settings, clock=FrozenClock(T0), mailer=OutboxMailer(), blob_store=LocalFsBlobStore(tmp_path / "blobs"),
        llm=CassetteUpstream.from_dir(CASSETTES, settings),
        embedder=FakeEmbedder(settings.cbg_embed_model_id, settings.cbg_embed_dims),
        tts=FakeTts(),
        images=FakeImages(),
    )
    yield context
    await context.engine.dispose()


@pytest.fixture
def clock(ctx: AppContext) -> FrozenClock:
    assert isinstance(ctx.clock, FrozenClock)
    return ctx.clock


@pytest.fixture
def outbox(ctx: AppContext) -> OutboxMailer:
    assert isinstance(ctx.mailer, OutboxMailer)
    return ctx.mailer


@pytest.fixture
def app(ctx: AppContext):
    return create_app(ctx=ctx)


def make_client(app, base_url: str, origin: str | None) -> httpx.AsyncClient:  # noqa: ANN001
    headers = {"Origin": origin} if origin else {}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url, headers=headers)


@pytest.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:  # noqa: ANN001
    """Browser on createbegreat.com/auth talking to api.* (same site)."""
    async with make_client(app, API, WEB_ORIGIN) as c:
        yield c


@pytest.fixture
async def admin_client(app) -> AsyncIterator[httpx.AsyncClient]:  # noqa: ANN001
    async with make_client(app, ADMIN, ADMIN_ORIGIN) as c:
        yield c


@pytest.fixture
async def desktop_http(app) -> AsyncIterator[httpx.AsyncClient]:  # noqa: ANN001
    """The desktop app: no cookies, no Origin."""
    async with make_client(app, API, None) as c:
        yield c
