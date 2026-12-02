"""Row-level security context for ``rag_sources`` / ``rag_chunks``.

Every transaction that touches them first runs :func:`as_user`, which sets
``cbg.user_id`` for that transaction only (``set_config(..., true)``). The
policy compares each row's ``user_id`` with it, so a query that forgets its
``WHERE user_id = …`` still sees only the caller's rows, and none without it.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def as_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    await session.execute(text("SELECT set_config('cbg.user_id', :u, true)"), {"u": str(user_id)})
