"""Fair use without meters (spec §2.5, D3-8).

* burst: a per-user token bucket (20, refill 1 per 3 s), shared by AI endpoints
* concurrency: 2 in-flight generations per user (lease, 120 s expiry)
* daily soft ceiling: past 600 generations/day the bucket refills 4× slower
* consult: 30 model reviews per day
* tool-calling chat: a writer turn takes one token; each continuation round (tool results going back) takes
  ``cbg_ai_chat_step_cost`` and is not a generation for the daily ceiling ("chat:step")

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
# Phase 14 Stage 1: a canvas continuation round ("chat:canvas:step") is priced and counted like Ask's ("chat:step");
# Stage 1A: so is the Lead's ("chat:lead:step")
NOT_GENERATIONS = {"retrieve", "speech", "images", "consult:background", "chat:step", "chat:canvas:step", "chat:lead:step"}


def limited(retry_after: float) -> ApiError:
    return ApiError(429, "fair_use_limited", MESSAGE, retry_after=max(1, math.ceil(retry_after)))


def _next_midnight(now: datetime) -> float:
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (tomorrow - now).total_seconds()


async def admit(ctx: AppContext, user_id: uuid.UUID, *, generation: bool, consult: bool = False,
                cost: float = 1.0) -> bool:
    """Take ``cost`` from the bucket (one request by default) and a generation lease. Returns True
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
        generations = sum(n for f, n in usage if f not in NOT_GENERATIONS)
        rate = 1.0 / s.cbg_ai_refill_seconds
        if generations >= s.cbg_ai_daily_soft_ceiling:
            rate /= s.cbg_ai_soft_ceiling_slowdown
        elapsed = max(0.0, (now - b.refreshed_at).total_seconds())
        tokens = min(float(s.cbg_ai_burst), b.tokens + elapsed * rate)
        if consult and sum(n for f, n in usage if f.startswith("consult")) >= s.cbg_ai_consult_per_day:
            await session.rollback()
            raise limited(_next_midnight(now))
        if tokens < cost:
            await session.rollback()
            raise limited((cost - tokens) / rate)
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
        b.tokens = tokens - cost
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


async def admit_units(ctx: AppContext, user_id: uuid.UUID, kind: str, cost: float) -> None:
    """Phase 04 buckets (D4-13): speech in characters, images in images. Invisible; past the
    daily soft ceiling the refill slows (never a hard wall)."""
    s = ctx.settings
    now = ctx.clock.now()
    if kind == "speech":
        cap, rate = float(s.cbg_tts_burst_chars), s.cbg_tts_refill_chars_per_second
        ceiling, col, tcol, rcol = s.cbg_tts_daily_soft_ceiling_chars, AiUsage.characters, "speech_tokens", "speech_refreshed_at"
    else:
        cap, rate = float(s.cbg_image_burst), 1.0 / s.cbg_image_refill_seconds
        ceiling, col, tcol, rcol = s.cbg_image_daily_soft_ceiling, AiUsage.images, "image_tokens", "image_refreshed_at"
    async with ctx.sessionmaker() as session:
        await session.execute(
            pg_insert(AiBucket)
            .values(user_id=user_id, tokens=float(s.cbg_ai_burst), refreshed_at=now, inflight=0)
            .on_conflict_do_nothing()
        )
        b = await session.scalar(select(AiBucket).where(AiBucket.user_id == user_id).with_for_update())
        assert b is not None
        used_today = int(await session.scalar(
            select(func.coalesce(func.sum(col), 0)).where(AiUsage.user_id == user_id, AiUsage.day == now.date())
        ) or 0)
        if used_today >= ceiling:
            rate /= s.cbg_ai_soft_ceiling_slowdown
        tokens = getattr(b, tcol)
        refreshed = getattr(b, rcol)
        tokens = cap if tokens is None else min(cap, tokens + max(0.0, (now - refreshed).total_seconds()) * rate)
        if tokens < cost:
            wait = (cost - tokens) / rate
            await session.rollback()
            raise limited(wait)
        setattr(b, tcol, tokens - cost)
        setattr(b, rcol, now)
        await session.commit()


async def record_usage(
    ctx: AppContext, user_id: uuid.UUID, feature: str, *, input_tokens: int = 0, output_tokens: int = 0,
    dropped: int = 0, errors: int = 0, characters: int = 0, cache_hits: int = 0, images: int = 0,
) -> None:
    """Daily aggregate per (user, day, feature). The feature key may name the
    internal specialist; it is never shown to the writer."""
    async with ctx.sessionmaker() as session:
        stmt = pg_insert(AiUsage).values(
            user_id=user_id, day=ctx.clock.now().date(), feature=feature, requests=1,
            input_tokens=input_tokens, output_tokens=output_tokens, dropped=dropped, errors=errors,
            characters=characters, cache_hits=cache_hits, images=images,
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
                    "characters": AiUsage.characters + stmt.excluded.characters,
                    "cache_hits": AiUsage.cache_hits + stmt.excluded.cache_hits,
                    "images": AiUsage.images + stmt.excluded.images,
                },
            )
        )
        await session.commit()
