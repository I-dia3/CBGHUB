"""Ops CLI: staff provisioning (audited as cli:<user>) and chain verification."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

from sqlalchemy import select, text

from app.config import parse_key32
from app.db.models import AdminAuditLog, StaffUser
from tests.conftest import APP_URL, OWNER_URL, SERVER_DIR


async def cli(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "CBG_ENV": "test",
        "DATABASE_URL": APP_URL,
        "MIGRATION_DATABASE_URL": OWNER_URL,
        "PYTHONPATH": str(SERVER_DIR),
    }
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "app.cli", *args],
        input=stdin,
        cwd=SERVER_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


async def test_gen_secrets_are_distinct_and_valid():
    r = await cli("gen-secrets")
    values = dict(line.split("=", 1) for line in r.stdout.strip().splitlines())
    assert len(set(values.values())) == 6
    for k in ("CBG_LICENSE_SIGNING_KEY", "CBG_KEK", "CBG_STAFF_TOTP_KEY", "CBG_STAMP_AUTHORITY_KEY"):
        assert parse_key32(values[k]) is not None


async def test_create_super_admin_prints_totp_uri_and_audits(ctx):
    r = await cli(
        "create-super-admin", "--email", "Ops@CBG.example.com", "--name", "Ops", "--password-stdin",
        stdin="a long ops password\n",
    )
    assert r.returncode == 0, r.stderr
    assert "otpauth://totp/CBG%20Staff:ops%40cbg.example.com" in r.stdout
    async with ctx.sessionmaker() as s:
        staff = await s.scalar(select(StaffUser).where(StaffUser.email == "ops@cbg.example.com"))
        assert staff is not None
        assert staff.role == "super_admin" and staff.totp_secret_enc and staff.mfa_enrolled_at
        assert staff.password_hash.startswith("$argon2id$")
        row = await s.scalar(select(AdminAuditLog).where(AdminAuditLog.action == "staff.create"))
        assert row is not None
        assert row.actor_email.startswith("cli:") and row.staff_id is None and row.target_staff_id == staff.id

    weak = await cli(
        "create-staff", "--email", "x@cbg.example.com", "--name", "X", "--role", "support",
        "--reason", "new support hire", "--password-stdin", stdin="short\n",
    )
    assert weak.returncode != 0
    no_mfa = await cli(
        "create-staff", "--email", "y@cbg.example.com", "--name", "Y", "--role", "support",
        "--reason", "new support hire", "--password-stdin", "--no-totp", stdin="a long password 1\n",
    )
    assert no_mfa.returncode == 1 and "mfa_required" in no_mfa.stderr


async def test_last_super_admin_guard_and_verify_chain(ctx, owner_engine):
    await cli(
        "create-super-admin", "--email", "only@cbg.example.com", "--name", "Only", "--password-stdin",
        stdin="a long ops password\n",
    )
    r = await cli("disable-staff", "--email", "only@cbg.example.com", "--reason", "should be refused here")
    assert r.returncode == 1 and "last_super_admin" in r.stderr
    ok = await cli("verify-audit-chain")
    assert ok.returncode == 0 and "audit chain OK (1 entries" in ok.stdout
    async with owner_engine.begin() as c:
        await c.execute(text("ALTER TABLE admin_audit_logs DISABLE TRIGGER USER"))
        await c.execute(text("UPDATE admin_audit_logs SET actor_email = 'cli:someone-else'"))
        await c.execute(text("ALTER TABLE admin_audit_logs ENABLE TRIGGER USER"))
    bad = await cli("verify-audit-chain")
    assert bad.returncode == 2 and "BROKEN" in bad.stdout
