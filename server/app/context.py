"""Process-wide dependencies, built once by the app factory."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import branch_core
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.clock import Clock
from app.config import Settings
from app.security.keywrap import KeyWrapper
from app.security.passwords import PasswordService
from app.services.mailer import Mailer


@dataclass
class AppContext:
    settings: Settings
    clock: Clock
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    mailer: Mailer
    passwords: PasswordService
    key_wrapper: KeyWrapper
    license_seed: bytes = field(repr=False)
    license_public_key: bytes = b""
    # Phase 02: object store for encrypted vault blobs (app.services.vault.BlobStore)
    blob_store: Any = None
    # Phase 03: chat upstream (app.ai.upstream) and embedder (app.ai.embedder)
    llm: Any = None
    embedder: Any = None
    # Phase 04: speech (app.ai.speech) and image (app.ai.images) upstreams
    tts: Any = None
    images: Any = None
    # Phase 05: Stripe client (app.services.stripe_client)
    billing: Any = None

    def __post_init__(self) -> None:
        self.license_public_key = bytes(branch_core.public_key_from_seed(self.license_seed))

    @property
    def past_due_grace(self) -> timedelta:
        return timedelta(days=self.settings.cbg_past_due_grace_days)
