"""Phase 02 ops: migration 0002 backfill from a Phase 01 database, and the
gc-vault / rewrap-keys CLI commands."""

from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.models import AdminAuditLog
from tests.conftest import OWNER_URL
from tests.helpers import register
from tests.test_cli import cli


async def test_0002_backfills_genesis_keys_for_phase01_stamps(alembic, ctx, client):
    """A Phase 01 database (stamps, no key table) gains key 1 for every stamp."""
    body = await register(client)
    await ctx.engine.dispose()
    assert alembic("downgrade", "0001").returncode == 0
    eng = create_async_engine(OWNER_URL)
    try:
        async with eng.connect() as c:
            assert (await c.execute(text("SELECT count(*) FROM creator_stamps"))).scalar() == 1
        up = alembic("upgrade", "head")
        assert up.returncode == 0, up.stderr
        async with eng.connect() as c:
            row = (
                await c.execute(
                    text(
                        "SELECT k.key_number, k.status, k.certificate, k.public_key = s.public_key, s.creator_stamp_id "
                        "FROM creator_stamp_keys k JOIN creator_stamps s ON s.id = k.stamp_id"
                    )
                )
            ).one()
        # The certificate is issued by the app on first use (migrations never see secrets).
        assert tuple(row) == (1, "active", None, True, body["creator_stamp"]["creator_stamp_id"])
    finally:
        await eng.dispose()
        assert alembic("upgrade", "head").returncode == 0


async def test_0002_downgrade_keeps_append_only_provenance_history(alembic, ctx):
    """Audit rows can't be deleted, so the downgrade must not choke on them."""
    from app.services import audit
    from app.services.audit import Actor, RequestMeta

    async with ctx.sessionmaker() as s:
        await audit.append(s, now=ctx.clock.now(), actor=Actor.cli("t"), category="provenance",
                           action="stamp.rotate", reason="regression: downgrade with history", meta=RequestMeta())
        await s.commit()
    await ctx.engine.dispose()
    try:
        down = alembic("downgrade", "0001")
        assert down.returncode == 0, down.stderr
    finally:
        assert alembic("upgrade", "head").returncode == 0
    async with ctx.sessionmaker() as s:
        assert (await s.scalar(select(AdminAuditLog.category))) == "provenance"


async def test_gc_vault_and_rewrap_commands(ctx):
    dry = await cli("gc-vault", "--dry-run")
    assert dry.returncode == 0 and dry.stdout.startswith("would delete: 0 revisions"), dry.stdout + dry.stderr
    real = await cli("gc-vault")
    assert real.returncode == 0 and real.stdout.startswith("deleted:"), real.stdout + real.stderr
    rewrap = await cli("rewrap-keys")
    assert rewrap.returncode == 0 and "re-wrapped 0 vault keys" in rewrap.stdout, rewrap.stdout + rewrap.stderr
    async with ctx.sessionmaker() as s:
        actions = (await s.scalars(select(AdminAuditLog.action).where(AdminAuditLog.category == "system"))).all()
    assert sorted(actions) == ["system.kek_rewrap", "system.vault_gc"]
