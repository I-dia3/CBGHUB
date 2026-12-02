"""Fair use without meters (spec §2.5, D3-8).

* burst: a per-user token bucket (20, refill 1 per 3 s), shared by AI endpoints
* concurrency: 2 in-flight generations per user (lease, 120 s expiry)
* daily soft ceiling: past 600 generations/day the bucket refills 4× slower
* consult: 30 model reviews per day

Over a limit → ``429 fair_use_limited`` with a calm message and ``retry_after``,
never a count. ``ai_usage`` keeps daily aggregates (counts only, no content).
Each check runs in its own short transaction, independent of the request's.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.context import AppContext
from app.db.models import AiBucket, AiUsage
from app.errors import ApiError

MESSAGE = "You've been working fast — give it a minute."


def limited(retry_after: float) -> ApiError:
    return ApiError(429, "fair_use_limited", MESSAGE, retry_after=max(1, math.ceil(retry_after)))


def _next_midnight(now: datetime) -> float:
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (tomorrow - now).total_seconds()


async def admit(ctx: AppContext, user_id: uuid.UUID, *, generation: bool, consult: bool = False) -> bool:
    """Take one request from the bucket (and a generation lease). Returns True
    when a lease was taken; the caller must then :func:`release` it."""
    s = ctx.settings
    now = ctx.clock.now()
    async with ctx.sessionmaker() as session:
        await session.execute(
            pg_insert(AiBucket)
            .values(user_id=user_id, tokens=float(s.cbg_ai_burst), refreshed_at=now, inflight=0)
            .on_conflict_do_nothing()
        )
        b = await session.scalar(select(AiBucket).where(AiBucket.user_id == user_id).with_for_update())
        assert b is not None
        usage = (
            await session.execute(
                select(AiUsage.feature, AiUsage.requests).where(AiUsage.user_id == user_id, AiUsage.day == now.date())
            )
        ).all()
        generations = sum(n for f, n in usage if f != "retrieve")
        rate = 1.0 / s.cbg_ai_refill_seconds
        if generations >= s.cbg_ai_daily_soft_ceiling:
            rate /= s.cbg_ai_soft_ceiling_slowdown
        elapsed = max(0.0, (now - b.refreshed_at).total_seconds())
        tokens = min(float(s.cbg_ai_burst), b.tokens + elapsed * rate)
        if consult and sum(n for f, n in usage if f.startswith("consult")) >= s.cbg_ai_consult_per_day:
            await session.rollback()
            raise limited(_next_midnight(now))
        if tokens < 1.0:
            await session.rollback()
            raise limited((1.0 - tokens) / rate)
        leased = False
        if generation:
            inflight = b.inflight if b.inflight_until and b.inflight_until > now else 0
            if inflight >= s.cbg_ai_concurrency:
                wait = (b.inflight_until - now).total_seconds() if b.inflight_until else 5.0
                await session.rollback()
                raise limited(wait)
            b.inflight = inflight + 1
            b.inflight_until = now + timedelta(seconds=s.cbg_ai_lease_seconds)
            leased = True
        b.tokens = tokens - 1.0
        b.refreshed_at = now
        await session.commit()
        return leased


async def release(ctx: AppContext, user_id: uuid.UUID) -> None:
    async with ctx.sessionmaker() as session:
        await session.execute(
            update(AiBucket)
            .where(AiBucket.user_id == user_id)
            .values(inflight=func.greatest(AiBucket.inflight - 1, 0))
        )
        await session.commit()


async def record_usage(
    ctx: AppContext, user_id: uuid.UUID, feature: str, *, input_tokens: int = 0, output_tokens: int = 0,
    dropped: int = 0, errors: int = 0,
) -> None:
    """Daily aggregate per (user, day, feature). The feature key may name the
    internal specialist; it is never shown to the writer."""
    async with ctx.sessionmaker() as session:
        stmt = pg_insert(AiUsage).values(
            user_id=user_id, day=ctx.clock.now().date(), feature=feature, requests=1,
            input_tokens=input_tokens, output_tokens=output_tokens, dropped=dropped, errors=errors,
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["user_id", "day", "feature"],
                set_={
                    "requests": AiUsage.requests + 1,
                    "input_tokens": AiUsage.input_tokens + stmt.excluded.input_tokens,
                    "output_tokens": AiUsage.output_tokens + stmt.excluded.output_tokens,
                    "dropped": AiUsage.dropped + stmt.excluded.dropped,
                    "errors": AiUsage.errors + stmt.excluded.errors,
                },
            )
        )
        await session.commit()
