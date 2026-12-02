from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.context import AppContext


def test_downgrade_then_upgrade_and_no_drift(alembic):
    assert alembic("downgrade", "base").returncode == 0
    up = alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr
    check = alembic("check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert alembic("current").stdout.strip().startswith("0005")


async def test_extensions_and_seed(owner_engine: AsyncEngine):
    async with owner_engine.connect() as c:
        exts = set((await c.execute(text("SELECT extname FROM pg_extension"))).scalars())
        assert {"vector", "citext", "pgcrypto"} <= exts
        # pgvector actually works.
        assert (await c.execute(text("SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector"))).scalar() == 1.0
        row = (await c.execute(text("SELECT display_name, status, allowed_redirect_uris, lease_ttl_days FROM app_registry WHERE app_id='branch'"))).one()
        assert tuple(row) == ("Branch", "active", ["branch://auth-callback"], 14)


async def test_owner_role_is_not_superuser(owner_engine: AsyncEngine):
    async with owner_engine.connect() as c:
        assert (await c.execute(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"))).scalar() is False


@pytest.mark.parametrize(
    ("table", "privileges"),
    [
        ("admin_audit_logs", {"INSERT", "SELECT"}),
        ("creator_stamps", {"INSERT", "SELECT"}),
        ("app_registry", {"SELECT", "UPDATE"}),  # Phase 05: audited Hub catalogue edits
        ("staff_users", {"INSERT", "SELECT", "UPDATE"}),
        ("users", {"DELETE", "INSERT", "SELECT", "UPDATE"}),
    ],
)
async def test_app_role_table_privileges(ctx: AppContext, table: str, privileges: set[str]):
    async with ctx.engine.connect() as c:
        got = set(
            (
                await c.execute(
                    text(
                        "SELECT privilege_type FROM information_schema.role_table_grants "
                        "WHERE grantee = 'cbg_app' AND table_name = :t"
                    ),
                    {"t": table},
                )
            ).scalars()
        )
    assert got == privileges


async def test_app_role_cannot_ddl(ctx: AppContext):
    async with ctx.engine.connect() as c:
        with pytest.raises(Exception, match="permission denied"):
            await c.execute(text("CREATE TABLE nope (id int)"))
